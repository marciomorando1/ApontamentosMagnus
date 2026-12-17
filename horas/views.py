import csv
import calendar
import json
import logging
import re
import unicodedata
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from pprint import pformat
from urllib.parse import urlparse, urlencode, urlunparse
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import requests
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import ProtectedError, Q
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.generic import RedirectView, TemplateView
from zeep import Client as ZeepClient
from zeep.helpers import serialize_object
from zeep.transports import Transport

from .forms import (
    AgendaAtividadeForm,
    ClienteEditForm,
    ClienteForm,
    ClienteImportForm,
    ConfiguracaoSistemaForm,
    EstimativaForm,
    EstimativaItemCreateFormSet,
    EstimativaItemFormSet,
    FaseForm,
    FolgaFeriadoForm,
    DurationField,
    OrcamentoForm,
    OrcamentoImportForm,
    REGISTRO_DESCRICAO_MAX_LENGTH,
    RegistroForm,
    RequiredPasswordChangeForm,
    ServicoForm,
    SolicitacaoHorasForm,
    SolicitacaoForm,
    SolicitacaoPainelForm,
)
from .models import (
    AgendaAtividade,
    Cliente,
    ConfiguracaoSistema,
    Estimativa,
    Fase,
    FolgaFeriado,
    LogRotina,
    Orcamento,
    OrcamentoServico,
    Registro,
    Servico,
    SolicitacaoHoras,
    Solicitacao,
    UserProfile,
)


XLSX_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
ET.register_namespace('', XLSX_NS)
ET.register_namespace('r', REL_NS)
User = get_user_model()
logger = logging.getLogger(__name__)
ERP_CLIENTES_WSDL_URL = 'https://wsadmin.magnus.com.br/g5-senior-services/sapiens_Synccom_magnus_agenda?wsdl'
ERP_CLIENTES_TIMEOUT = 30
ERP_ORCAMENTOS_TIMEOUT = 60
ERP_CLIENTES_INTERNAL_BASE_URL = 'http://srvsnr01:8088'
ERP_CLIENTES_PUBLIC_BASE_URL = 'https://wsadmin.magnus.com.br'
ERP_CLIENTES_SERVICE_PATH = '/g5-senior-services/sapiens_Synccom_magnus_agenda'
ERP_CLIENTES_PUBLIC_HOST = 'wsadmin.magnus.com.br'
ERP_MODAL_MESSAGE_TAG = 'erp-modal-return'
TIMER_ERP_MESSAGE_TAG = ERP_MODAL_MESSAGE_TAG
MONTH_LABELS = [
    '',
    'Janeiro',
    'Fevereiro',
    'MarÃ§o',
    'Abril',
    'Maio',
    'Junho',
    'Julho',
    'Agosto',
    'Setembro',
    'Outubro',
    'Novembro',
    'Dezembro',
]


def _build_timer_rows_from_post(request):
    rows = [
        {
            'hora_inicio': request.POST.get('hora_inicio', '').strip(),
            'hora_fim': request.POST.get('hora_fim', '').strip(),
            'descricao': request.POST.get('descricao', '').strip(),
        }
    ]

    extra_inicios = request.POST.getlist('extra_hora_inicio')
    extra_fins = request.POST.getlist('extra_hora_fim')
    extra_descricoes = request.POST.getlist('extra_descricao')

    for inicio, fim, descricao in zip(extra_inicios, extra_fins, extra_descricoes):
        rows.append(
            {
                'hora_inicio': inicio.strip(),
                'hora_fim': fim.strip(),
                'descricao': descricao.strip(),
            }
        )
    return rows


def _build_registro_forms_from_timer_post(request):
    rows = _build_timer_rows_from_post(request)
    common_data = {
        'data': request.POST.get('data', ''),
        'orcamento': request.POST.get('orcamento', ''),
        'fase': request.POST.get('fase', ''),
        'servico': request.POST.get('servico', ''),
    }
    return [
        RegistroForm(
            {
                **common_data,
                'hora_inicio': row['hora_inicio'],
                'hora_fim': row['hora_fim'],
                'descricao': row['descricao'],
            },
            restrict_servicos_by_orcamento=True,
        )
        for row in rows
    ]


def _save_registro_forms(row_forms, user, *, processado=Registro.PROCESSADO_NAO):
    with transaction.atomic():
        registros = []
        for form in row_forms:
            registro = form.save(commit=False)
            registro.user = user
            registro.processado = processado
            registro.processado_por = user if processado == Registro.PROCESSADO_SIM else None
            registro.save()
            registros.append(registro)
    return registros


def _add_model_validation_to_form(form, error):
    if hasattr(error, 'message_dict'):
        for field, messages_list in error.message_dict.items():
            target_field = field if field in form.fields else None
            for message in messages_list:
                form.add_error(target_field, message)
        return
    for message in error.messages:
        form.add_error(None, message)


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return None


def _parse_month(value):
    if not value:
        return date.today().replace(day=1)
    try:
        return datetime.strptime(value, '%Y-%m').date().replace(day=1)
    except ValueError:
        return date.today().replace(day=1)


def _base_registros_queryset(user, *, include_all_users=False):
    queryset = Registro.objects.select_related('user', 'user__profile', 'orcamento', 'fase', 'servico')
    if include_all_users:
        return queryset
    return queryset.filter(user=user)


def _user_is_admin(user):
    if user.is_superuser:
        return True
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.is_administrador


def _user_is_terceiro(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.is_terceiro


def _user_is_gp(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.is_gerente_projetos or profile.is_administrador


def _user_is_project_manager(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.is_gerente_projetos


def _user_can_export_csv(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.exportacsv


def _base_agenda_queryset():
    return AgendaAtividade.objects.select_related('user', 'criado_por', 'orcamento', 'orcamento__pmo', 'servico')


def _base_folga_feriado_queryset():
    return FolgaFeriado.objects.select_related('user', 'criado_por')


def _folga_feriado_manage_queryset(user):
    return _base_folga_feriado_queryset().filter(criado_por=user)

def _agenda_manage_queryset(user):
    if _user_is_admin(user):
        return _base_agenda_queryset()
    if _user_is_gp(user):
        return _base_agenda_queryset().filter(Q(user=user) | Q(criado_por=user))
    return _base_agenda_queryset().filter(user=user, criado_por=user)


def _can_manage_agenda_activity(user, atividade):
    if _user_is_admin(user):
        return True
    if _user_is_gp(user):
        return atividade.user_id == user.pk or atividade.criado_por_id == user.pk
    return atividade.user_id == user.pk and atividade.criado_por_id == user.pk


def _month_bounds(month_start):
    first_day = month_start.replace(day=1)
    last_day = date(
        first_day.year,
        first_day.month,
        calendar.monthrange(first_day.year, first_day.month)[1],
    )
    return first_day, last_day


def _month_navigation(month_start):
    prev_month = (month_start.replace(day=1) - timedelta(days=1)).replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return prev_month, next_month


def _is_weekday(day):
    return day.weekday() < 5


def _build_agenda_calendar(month_start, atividades, selected_users=None, folgas_feriados=None):
    first_day, last_day = _month_bounds(month_start)
    cal = calendar.Calendar(firstweekday=6)
    atividades_por_dia = defaultdict(list)
    folgas_por_dia = defaultdict(list)
    selected_users = list(selected_users or [])

    for atividade in atividades:
        current_day = max(atividade.data_inicio, first_day)
        final_day = min(atividade.data_fim, last_day)
        while current_day <= final_day:
            if _is_weekday(current_day):
                atividades_por_dia[current_day].append(atividade)
            current_day += timedelta(days=1)

    for folga in folgas_feriados or []:
        current_day = max(folga.data_inicio, first_day)
        final_day = min(folga.data_fim, last_day)
        while current_day <= final_day:
            folgas_por_dia[current_day].append(folga)
            current_day += timedelta(days=1)

    for items in atividades_por_dia.values():
        items.sort(
            key=lambda atividade: (
                atividade.hora_inicio is None,
                atividade.hora_inicio,
                atividade.titulo,
                atividade.pk,
            )
        )
    for items in folgas_por_dia.values():
        items.sort(key=lambda folga: (folga.descricao, folga.pk))

    weeks = []
    for week in cal.monthdatescalendar(first_day.year, first_day.month):
        week_days = []
        for day in week:
            items = list(atividades_por_dia.get(day, []))
            folgas_items = list(folgas_por_dia.get(day, []))
            user_groups = []
            if selected_users:
                for selected_user in selected_users:
                    user_items = [
                        atividade for atividade in items if atividade.user_id == selected_user.pk
                    ]
                    user_folgas = [
                        folga
                        for folga in folgas_items
                        if folga.abrangencia_todos or folga.user_id == selected_user.pk
                    ]
                    user_groups.append(
                        {
                            'user': selected_user,
                            'atividades': user_items,
                            'folgas_feriados': user_folgas,
                            'total_items': len(user_items) + len(user_folgas),
                        }
                    )
            week_days.append(
                {
                    'date': day,
                    'in_month': day.month == first_day.month,
                    'is_today': day == date.today(),
                    'atividades': items,
                    'folgas_feriados': folgas_items,
                    'user_groups': user_groups,
                }
            )
        weeks.append(week_days)
    return weeks

def _agenda_filter_context(month_start, selected_users):
    prev_month, next_month = _month_navigation(month_start)
    return {
        'mes': month_start.strftime('%Y-%m'),
        'mes_label': f'{MONTH_LABELS[month_start.month]} de {month_start.year}',
        'mes_anterior': prev_month.strftime('%Y-%m'),
        'mes_proximo': next_month.strftime('%Y-%m'),
        'selected_users': selected_users,
    }


def _filter_registros(request, *, allow_usuario_filter=False, usuario_filter_permission=None):
    can_filter_usuario = allow_usuario_filter and (
        usuario_filter_permission(request.user)
        if usuario_filter_permission
        else _user_can_export_csv(request.user)
    )
    queryset = _base_registros_queryset(request.user, include_all_users=can_filter_usuario)
    data_inicial = _parse_date(request.GET.get('de'))
    data_final = _parse_date(request.GET.get('ate'))
    orcamento_id = request.GET.get('orcamento')
    usuario_id = request.GET.get('usuario') if can_filter_usuario else ''

    if not data_inicial and not data_final:
        data_inicial = date.today()
        data_final = date.today()

    if data_inicial and data_final and data_inicial > data_final:
        messages.error(request, 'A data inicial deve ser menor ou igual Ã  data final.')
        data_inicial, data_final = data_final, data_inicial

    if data_inicial:
        queryset = queryset.filter(data__gte=data_inicial)
    if data_final:
        queryset = queryset.filter(data__lte=data_final)
    if orcamento_id:
        queryset = queryset.filter(orcamento_id=orcamento_id)
    if usuario_id:
        queryset = queryset.filter(user_id=usuario_id)

    return (
        queryset.order_by('data', 'hora_inicio', 'criado_em'),
        data_inicial,
        data_final,
        orcamento_id,
        usuario_id,
    )


def _query_string(request):
    return request.META.get('QUERY_STRING', '')


def _sanitize_filename_part(value):
    value = re.sub(r'[<>:"/\\|?*\r\n\t]+', ' ', value or '')
    value = re.sub(r'\s+', ' ', value).strip(' .')
    return value or 'Sem preenchimento'


def _format_decimal_hours(value):
    total_minutes = int(round((value or 0) * 60))
    hours, minutes = divmod(total_minutes, 60)
    return f'{hours}h{minutes:02d}'


def _base_estimativas_queryset(user):
    return Estimativa.objects.prefetch_related('itens').filter(user=user)


def _filter_estimativas(request):
    queryset = _base_estimativas_queryset(request.user)
    data_inicial = _parse_date(request.GET.get('de'))
    data_final = _parse_date(request.GET.get('ate'))
    cliente = request.GET.get('cliente', '').strip()

    if data_inicial and data_final and data_inicial > data_final:
        messages.error(request, 'A data inicial deve ser menor ou igual Ã  data final.')
        data_inicial, data_final = data_final, data_inicial

    if data_inicial:
        queryset = queryset.filter(criado_em__date__gte=data_inicial)
    if data_final:
        queryset = queryset.filter(criado_em__date__lte=data_final)
    if cliente:
        queryset = queryset.filter(cliente__icontains=cliente)

    return queryset, {
        'de': data_inicial.isoformat() if data_inicial else '',
        'ate': data_final.isoformat() if data_final else '',
        'cliente': cliente,
    }


def _agenda_selected_users(request):
    if not _user_is_gp(request.user):
        return [request.user]

    user_ids = []
    for value in request.GET.getlist('usuario'):
        if not value:
            continue
        try:
            user_ids.append(int(value))
        except (TypeError, ValueError) as exc:
            raise Http404 from exc

    if not user_ids:
        return []

    users = list(User.objects.filter(pk__in=user_ids).order_by('username'))
    if len(users) != len(set(user_ids)):
        raise Http404
    return users


def _agenda_selected_user(request):
    selected_users = _agenda_selected_users(request)
    return selected_users[0] if len(selected_users) == 1 else None


def _agenda_folga_feriado_queryset(request, selected_users, month_start):
    if not selected_users:
        return _base_folga_feriado_queryset().none()

    month_first_day, month_last_day = _month_bounds(month_start)
    return (
        _base_folga_feriado_queryset()
        .filter(
            Q(user__in=selected_users) | Q(abrangencia_todos=True),
            data_inicio__lte=month_last_day,
            data_fim__gte=month_first_day,
        )
        .order_by('-abrangencia_todos', 'user__username', 'data_inicio', 'data_fim', 'descricao', 'pk')
    )

def _agenda_list_queryset(request, selected_users, month_start):
    if not selected_users:
        return _base_agenda_queryset().none()

    month_first_day, month_last_day = _month_bounds(month_start)
    return (
        _base_agenda_queryset()
        .filter(
            user__in=selected_users,
            data_inicio__lte=month_last_day,
            data_fim__gte=month_first_day,
        )
        .order_by('user__username', 'data_inicio', 'hora_inicio', 'titulo', 'pk')
    )


def _agenda_users_for_filter():
    return User.objects.filter(is_active=True).order_by('username')


def _normalize_agenda_users(selected_users):
    if selected_users is None:
        return []
    if hasattr(selected_users, 'pk'):
        return [selected_users]
    return list(selected_users)


def _build_agenda_query(month_start, selected_users):
    selected_users = _normalize_agenda_users(selected_users)
    query = [('mes', month_start.strftime('%Y-%m'))]
    for selected_user in selected_users:
        query.append(('usuario', selected_user.pk))
    return query


def _build_agenda_url(month_start, selected_users):
    params = urlencode(_build_agenda_query(month_start, selected_users))
    return f"{reverse('horas:agenda')}?{params}" if params else reverse('horas:agenda')


def _build_agenda_create_url(month_start, selected_users, data=None):
    selected_users = _normalize_agenda_users(selected_users)
    query = [('mes', month_start.strftime('%Y-%m'))]
    if data is not None:
        query.insert(0, ('data', data.isoformat()))
    if len(selected_users) == 1:
        query.append(('usuario', selected_users[0].pk))
    return f"{reverse('horas:agenda_nova')}?{urlencode(query)}"


def _save_estimativa_formset(formset):
    itens = formset.save(commit=False)

    for deleted_item in formset.deleted_objects:
        deleted_item.delete()

    order = 1
    for item in itens:
        if not item.ordem:
            item.ordem = order
        item.save()
        order += 1


def _cell_position(ref):
    match = re.match(r'([A-Z]+)(\d+)', ref)
    if not match:
        return 0, 0
    col, row = match.groups()
    col_num = 0
    for char in col:
        col_num = col_num * 26 + ord(char) - ord('A') + 1
    return int(row), col_num


def _find_or_create_row(sheet_data, row_number):
    ns = {'m': XLSX_NS}
    for row in sheet_data.findall('m:row', ns):
        if int(row.attrib.get('r', '0')) == row_number:
            return row

    row = ET.Element(f'{{{XLSX_NS}}}row', {'r': str(row_number)})
    inserted = False
    for index, existing in enumerate(list(sheet_data)):
        if int(existing.attrib.get('r', '0')) > row_number:
            sheet_data.insert(index, row)
            inserted = True
            break
    if not inserted:
        sheet_data.append(row)
    return row


def _find_or_create_cell(row, ref):
    ns = {'m': XLSX_NS}
    for cell in row.findall('m:c', ns):
        if cell.attrib.get('r') == ref:
            return cell

    cell = ET.Element(f'{{{XLSX_NS}}}c', {'r': ref})
    _, target_col = _cell_position(ref)
    inserted = False
    for index, existing in enumerate(list(row)):
        _, existing_col = _cell_position(existing.attrib.get('r', ''))
        if existing_col > target_col:
            row.insert(index, cell)
            inserted = True
            break
    if not inserted:
        row.append(cell)
    return cell


def _set_cell_value(sheet_data, ref, value):
    row_number, _ = _cell_position(ref)
    row = _find_or_create_row(sheet_data, row_number)
    cell = _find_or_create_cell(row, ref)
    for child in list(cell):
        cell.remove(child)

    if isinstance(value, Decimal):
        value = float(value)

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        cell.attrib.pop('t', None)
        ET.SubElement(cell, f'{{{XLSX_NS}}}v').text = str(value)
        return

    text = '' if value is None else str(value)
    cell.attrib['t'] = 'inlineStr'
    inline = ET.SubElement(cell, f'{{{XLSX_NS}}}is')
    text_node = ET.SubElement(inline, f'{{{XLSX_NS}}}t')
    if text.strip() != text:
        text_node.attrib['{http://www.w3.org/XML/1998/namespace}space'] = 'preserve'
    text_node.text = text


def _clear_cell(sheet_data, ref):
    row_number, _ = _cell_position(ref)
    row = _find_or_create_row(sheet_data, row_number)
    cell = _find_or_create_cell(row, ref)
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop('t', None)


def _excel_time_value(hours):
    return float((hours or Decimal('0')) / Decimal('24'))


def _normalize_estimativa_text(value):
    text = unicodedata.normalize('NFKD', value or '')
    text = ''.join(char for char in text if not unicodedata.combining(char))
    return re.sub(r'\s+', ' ', text).strip().casefold()


def _item_horas_estimadas(item):
    return (item.horas_analise or Decimal('0')) + (item.horas_atividade or Decimal('0'))


def _build_ehm_totals(itens):
    activity_by_resource = defaultdict(lambda: Decimal('0'))
    analysis_hours = Decimal('0')
    gp_hours = Decimal('0')

    for item in itens:
        activity_by_resource[_normalize_estimativa_text(item.recurso)] += item.horas_atividade or Decimal('0')
        analysis_hours += item.horas_analise or Decimal('0')
        gp_hours += item.horas_gp or Decimal('0')

    if gp_hours == 0:
        gp_hours = Decimal('1')

    rows = {
        23: (activity_by_resource['consultoria de implantacao'], Decimal('238')),
        24: (gp_hours, Decimal('250')),
        25: (activity_by_resource['desenvolvedor'], Decimal('255')),
        26: (activity_by_resource['analista de infraestrutura'], Decimal('290')),
        27: (activity_by_resource['consultoria especializada'], Decimal('300')),
        28: (analysis_hours, Decimal('238')),
        29: (Decimal('0'), Decimal('230')),
    }
    total_proposta = sum((hours * rate for row, (hours, rate) in rows.items() if row <= 28), Decimal('0'))
    total_sem_analise = total_proposta - (analysis_hours * Decimal('238'))
    total_horas = sum((hours for row, (hours, _) in rows.items() if row <= 28), Decimal('0'))
    return rows, total_horas, total_proposta, total_sem_analise


def _build_estimativa_xlsx(estimativa):
    template_path = Path(settings.BASE_DIR) / 'templates_xlsx' / 'estimativa_template.xlsx'
    if not template_path.exists():
        raise FileNotFoundError('Modelo de estimativa XLSX nao encontrado.')

    output = BytesIO()
    with zipfile.ZipFile(template_path, 'r') as source, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as target:
        workbook = ET.fromstring(source.read('xl/workbook.xml'))
        rels = ET.fromstring(source.read('xl/_rels/workbook.xml.rels'))
        relmap = {rel.attrib['Id']: rel.attrib['Target'] for rel in rels}
        sheet_path = None
        for sheet in workbook.findall(f'{{{XLSX_NS}}}sheets/{{{XLSX_NS}}}sheet'):
            if 'Escopo' in sheet.attrib.get('name', ''):
                target_path = relmap[sheet.attrib[f'{{{REL_NS}}}id']]
                sheet_path = 'xl/' + target_path.lstrip('/').replace('../', '')
                break

        if not sheet_path:
            raise ValueError('Aba de escopo nao encontrada no modelo XLSX.')

        sheet_root = ET.fromstring(source.read(sheet_path))
        sheet_data = sheet_root.find(f'{{{XLSX_NS}}}sheetData')
        _set_cell_value(sheet_data, 'C2', estimativa.cliente)
        _set_cell_value(sheet_data, 'C3', estimativa.solicitante)
        _set_cell_value(sheet_data, 'C5', estimativa.projeto)
        _set_cell_value(sheet_data, 'C6', estimativa.sistema)

        itens = list(estimativa.itens.all())
        ehm_rows, total_horas, total_proposta, total_sem_analise = _build_ehm_totals(itens)
        _set_cell_value(sheet_data, 'C19', _excel_time_value(total_horas))
        _set_cell_value(sheet_data, 'C20', total_proposta)
        _set_cell_value(sheet_data, 'C21', total_sem_analise)

        for row_number, (hours, rate) in ehm_rows.items():
            _set_cell_value(sheet_data, f'C{row_number}', _excel_time_value(hours))
            _set_cell_value(sheet_data, f'H{row_number}', hours * rate)

        for index in range(max(len(itens), 10)):
            row_number = 37 + index
            if index < len(itens):
                item = itens[index]
                horas_estimadas = _item_horas_estimadas(item)
                values = {
                    'A': index + 1,
                    'B': item.modulo_processo,
                    'C': item.recurso,
                    'D': item.escopo,
                    'E': _excel_time_value(item.horas_analise),
                    'F': _excel_time_value(item.horas_atividade),
                    'G': _excel_time_value(item.horas_gp),
                    'H': _excel_time_value(horas_estimadas),
                }
            else:
                values = {'A': '', 'B': '', 'C': '', 'D': '', 'E': '', 'F': '', 'G': '', 'H': ''}

            for column, value in values.items():
                ref = f'{column}{row_number}'
                if value == '':
                    _clear_cell(sheet_data, ref)
                else:
                    _set_cell_value(sheet_data, ref, value)

        sheet_bytes = ET.tostring(sheet_root, encoding='utf-8', xml_declaration=True)
        for item in source.infolist():
            data = sheet_bytes if item.filename == sheet_path else source.read(item.filename)
            target.writestr(item, data)

    output.seek(0)
    return output


ORCAMENTO_IMPORT_HEADERS = [
    'orcamento',
    'cliente',
    'chamado',
    'descricao',
    'qtd_horas',
    'pmo',
]

CLIENTE_IMPORT_HEADERS = [
    'codigo',
    'nome',
]


XLSX_BUILTIN_DURATION_FORMAT_IDS = {'20', '21', '45', '46', '47'}


def _xlsx_duration_style_ids(workbook):
    if 'xl/styles.xml' not in workbook.namelist():
        return set()

    try:
        styles_root = ET.fromstring(workbook.read('xl/styles.xml'))
    except ET.ParseError:
        return set()

    custom_formats = {}
    for num_fmt in styles_root.findall(f'{{{XLSX_NS}}}numFmts/{{{XLSX_NS}}}numFmt'):
        num_fmt_id = num_fmt.attrib.get('numFmtId')
        format_code = (num_fmt.attrib.get('formatCode') or '').lower()
        if num_fmt_id:
            custom_formats[num_fmt_id] = format_code

    duration_style_ids = set()
    for index, xf in enumerate(styles_root.findall(f'{{{XLSX_NS}}}cellXfs/{{{XLSX_NS}}}xf')):
        num_fmt_id = xf.attrib.get('numFmtId')
        format_code = custom_formats.get(num_fmt_id, '')
        if num_fmt_id in XLSX_BUILTIN_DURATION_FORMAT_IDS or '[h]' in format_code:
            duration_style_ids.add(str(index))
    return duration_style_ids


def _xlsx_cell_text(cell, shared_strings, duration_style_ids=None):
    cell_type = cell.attrib.get('t')
    value = cell.find(f'{{{XLSX_NS}}}v')
    if cell_type == 'inlineStr':
        return ''.join(node.text or '' for node in cell.findall(f'.//{{{XLSX_NS}}}t'))
    if value is None or value.text is None:
        return ''
    if cell_type == 's':
        return shared_strings[int(value.text)]
    text = value.text
    if duration_style_ids and cell.attrib.get('s') in duration_style_ids:
        try:
            total_minutes = int(round(Decimal(text) * Decimal('24') * Decimal('60')))
        except InvalidOperation:
            pass
        else:
            hours, minutes = divmod(total_minutes, 60)
            return f'{hours}:{minutes:02d}'
    if re.fullmatch(r'\d+\.0+', text):
        return text.split('.', 1)[0]
    return text


def _read_orcamentos_xlsx(arquivo):
    try:
        with zipfile.ZipFile(arquivo, 'r') as workbook:
            shared_strings = []
            if 'xl/sharedStrings.xml' in workbook.namelist():
                shared_root = ET.fromstring(workbook.read('xl/sharedStrings.xml'))
                shared_strings = [
                    ''.join(node.text or '' for node in item.findall(f'.//{{{XLSX_NS}}}t'))
                    for item in shared_root.findall(f'{{{XLSX_NS}}}si')
                ]

            duration_style_ids = _xlsx_duration_style_ids(workbook)
            workbook_root = ET.fromstring(workbook.read('xl/workbook.xml'))
            rels_root = ET.fromstring(workbook.read('xl/_rels/workbook.xml.rels'))
            relmap = {rel.attrib['Id']: rel.attrib['Target'] for rel in rels_root}
            first_sheet = workbook_root.find(f'{{{XLSX_NS}}}sheets/{{{XLSX_NS}}}sheet')
            sheet_target = relmap[first_sheet.attrib[f'{{{REL_NS}}}id']]
            sheet_path = 'xl/' + sheet_target.lstrip('/').replace('../', '')
            sheet_root = ET.fromstring(workbook.read(sheet_path))
    except (AttributeError, IndexError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise ValueError('NÃ£o foi possÃ­vel ler a planilha XLSX enviada.') from exc

    rows = []
    for row in sheet_root.findall(f'.//{{{XLSX_NS}}}sheetData/{{{XLSX_NS}}}row'):
        values = {}
        for cell in row.findall(f'{{{XLSX_NS}}}c'):
            _, column = _cell_position(cell.attrib.get('r', ''))
            values[column] = _xlsx_cell_text(cell, shared_strings, duration_style_ids).strip()
        if values:
            last_column = max(values)
            rows.append([values.get(column, '') for column in range(1, last_column + 1)])
    return rows


def _find_pmo_user(value):
    lookup = _normalize_estimativa_text(value)
    if not lookup:
        return None

    for user in User.objects.filter(profile__is_pmo=True).select_related('profile').order_by('username'):
        user_keys = [
            _normalize_estimativa_text(user.username),
            _normalize_estimativa_text(user.get_full_name()),
        ]
        if lookup in user_keys:
            return user
    return None


def _clean_orcamento_import_hours(value, field):
    text = value.strip()
    if ':' not in text:
        try:
            number = Decimal(text.replace(',', '.'))
        except InvalidOperation:
            pass
        else:
            if Decimal('0') < number <= Decimal('1') and ('.' in text or ',' in text):
                return number * Decimal('24')
    return field.clean(value)



def _validate_clientes_import(rows):
    errors = []
    if not rows:
        return {}, ['A planilha esta vazia.']

    headers = [_normalize_estimativa_text(value) for value in rows[0]]
    while headers and not headers[-1]:
        headers.pop()
    if headers != CLIENTE_IMPORT_HEADERS:
        return {}, ['Os cabecalhos devem estar nesta ordem: codigo, nome.']

    clientes = {}
    for row_number, row in enumerate(rows[1:], start=2):
        values = (row + ['', ''])[:2]
        if not any(values):
            continue
        codigo, nome = (value.strip() for value in values)
        if not codigo:
            errors.append(f'Linha {row_number}: Codigo do cliente e obrigatorio.')
            continue
        if not codigo.isdigit():
            errors.append(f'Linha {row_number}: Codigo do cliente deve conter somente numeros.')
        if not nome:
            errors.append(f'Linha {row_number}: Nome do cliente e obrigatorio.')
        if codigo in clientes and clientes[codigo] != nome:
            errors.append(f'Linha {row_number}: o cliente {codigo} esta duplicado com nomes diferentes.')
        clientes[codigo] = nome

    if not clientes and not errors:
        errors.append('A planilha nao possui clientes para importar.')
    return clientes, errors


def _erp_value_to_text(value):
    if value is None:
        return ''
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return str(int(value))
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _get_erp_field(record, *field_names):
    if not isinstance(record, dict):
        return None
    fields_by_name = {str(key).lower(): value for key, value in record.items()}
    for field_name in field_names:
        value = fields_by_name.get(field_name.lower())
        if value is not None:
            return value
    return None


def _log_erp_payload(porta, payload):
    safe_payload = dict(payload)
    if 'password' in safe_payload:
        safe_payload['password'] = '***'
    logger.warning('Campos enviados ao ERP na porta %s:\n%s', porta, pformat(safe_payload, width=120))


def _erp_log_text(value):
    try:
        value = serialize_object(value)
    except (TypeError, ValueError):
        pass
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _safe_erp_payload(value):
    if isinstance(value, dict):
        return {
            key: '***' if str(key).lower() == 'password' else _safe_erp_payload(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_safe_erp_payload(item) for item in value]
    return value


def _registrar_chamada_erp(operacao, usuario, payload, chamada):
    requisicao = _erp_log_text(_safe_erp_payload(payload))
    try:
        response = chamada()
    except Exception as exc:
        retorno = _erp_log_text({'erro': type(exc).__name__, 'mensagem': str(exc)})
        try:
            LogRotina.objects.create(
                usuario_requisicao=usuario,
                operacao=operacao,
                requisicao_enviada=requisicao,
                retorno_recebido=retorno,
            )
        except Exception:
            logger.exception('Nao foi possivel gravar o log da chamada ERP %s.', operacao)
        raise

    try:
        LogRotina.objects.create(
            usuario_requisicao=usuario,
            operacao=operacao,
            requisicao_enviada=requisicao,
            retorno_recebido=_erp_log_text(response),
        )
    except Exception:
        logger.exception('Nao foi possivel gravar o log da chamada ERP %s.', operacao)
    return response


def _iter_erp_cliente_records(value):
    if isinstance(value, dict):
        if _get_erp_field(value, 'codcli', 'codCli') is not None and _get_erp_field(value, 'nomCli', 'nomcli') is not None:
            yield value
        for child in value.values():
            yield from _iter_erp_cliente_records(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_erp_cliente_records(child)


def _iter_erp_orcamento_records(value):
    if isinstance(value, dict):
        if _get_erp_field(value, 'numOrc', 'numorc') is not None:
            yield value
        for child in value.values():
            yield from _iter_erp_orcamento_records(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_erp_orcamento_records(child)


def _iter_erp_servico_records(value):
    if isinstance(value, dict):
        if _get_erp_field(value, 'codSer', 'codser') is not None:
            yield value
        for child in value.values():
            yield from _iter_erp_servico_records(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_erp_servico_records(child)


def _iter_erp_servico_orcamento_records(value):
    if isinstance(value, dict):
        if _get_erp_field(value, 'numOrc', 'numorc') is not None and _get_erp_field(value, 'codSer', 'codser') is not None:
            yield value
        for child in value.values():
            yield from _iter_erp_servico_orcamento_records(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_erp_servico_orcamento_records(child)


def _iter_erp_pedido_records(value):
    if isinstance(value, dict):
        if any(_get_erp_field(value, field) is not None for field in ('CodEmp', 'CodFil', 'NumPed', 'MsgRet')):
            yield value
        for child in value.values():
            yield from _iter_erp_pedido_records(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_erp_pedido_records(child)


def _extract_clientes_erp_data(response):
    clientes = {}
    errors = []
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return {}, [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']
    for record in _iter_erp_cliente_records(serialized_response):
        codigo = _erp_value_to_text(_get_erp_field(record, 'codcli', 'codCli'))
        nome = _erp_value_to_text(_get_erp_field(record, 'nomCli', 'nomcli'))
        if not codigo:
            errors.append('ERP retornou um cliente sem codigo.')
            continue
        if not codigo.isdigit():
            errors.append(f'ERP retornou codigo de cliente invalido: {codigo}.')
            continue
        if not nome:
            errors.append(f'ERP retornou o cliente {codigo} sem nome.')
            continue
        clientes[codigo] = nome

    if not clientes and not errors:
        errors.append('ERP nao retornou clientes para importar.')
    return clientes, errors


def _erp_wsdl_url(configuracao):
    base_url = (configuracao.url_erp if configuracao else ERP_CLIENTES_WSDL_URL).rstrip('/')
    if base_url.endswith('?wsdl'):
        return base_url
    parsed = urlparse(base_url)
    return f'{base_url}{ERP_CLIENTES_SERVICE_PATH}?wsdl'


def _erp_public_base_url(configuracao):
    base_url = (configuracao.url_erp if configuracao else '').rstrip('/')
    if not base_url:
        return ERP_CLIENTES_PUBLIC_BASE_URL
    parsed = urlparse(base_url)
    if base_url.endswith('?wsdl'):
        return urlunparse((parsed.scheme or 'http', parsed.netloc, '', '', '', ''))
    if (parsed.hostname or '').lower() == ERP_CLIENTES_PUBLIC_HOST:
        return base_url
    if (parsed.hostname or '').lower() == urlparse(ERP_CLIENTES_INTERNAL_BASE_URL).hostname:
        return base_url
    netloc = parsed.hostname or parsed.netloc
    if parsed.username or parsed.password:
        netloc = parsed.netloc.rsplit('@', 1)[-1]
    if ':' not in netloc:
        netloc = f'{netloc}:8088'
    return urlunparse((parsed.scheme or 'http', netloc, '', '', '', ''))


class SeniorErpTransport(Transport):
    def __init__(self, *args, public_base_url=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.public_base_url = public_base_url or ERP_CLIENTES_PUBLIC_BASE_URL

    def _rewrite_url(self, url):
        parsed_url = urlparse(url)
        internal_host = urlparse(ERP_CLIENTES_INTERNAL_BASE_URL).hostname
        if (parsed_url.hostname or '').lower() != internal_host:
            return url

        parsed_public_base = urlparse(self.public_base_url)
        return urlunparse(
            (
                parsed_public_base.scheme or parsed_url.scheme,
                parsed_public_base.netloc,
                parsed_url.path,
                parsed_url.params,
                parsed_url.query,
                parsed_url.fragment,
            )
        )

    def load(self, url):
        return super().load(self._rewrite_url(url))

    def post(self, address, message, headers):
        return super().post(self._rewrite_url(address), message, headers)


def _executar_operacao_erp(configuracao, operation_timeout, operacao, payload):
    session = requests.Session()
    transport = SeniorErpTransport(
        session=session,
        timeout=ERP_CLIENTES_TIMEOUT,
        operation_timeout=operation_timeout,
        public_base_url=_erp_public_base_url(configuracao),
    )
    client = ZeepClient(_erp_wsdl_url(configuracao), transport=transport)
    return getattr(client.service, operacao)(**payload)


def _buscar_clientes_erp(usuario=None):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return {}, ['Configure URL, usuario e senha do ERP antes de importar clientes.']

    payload = dict(
        user=configuracao.usuario_erp,
        password=configuracao.senha_erp,
        encryption=configuracao.encryption_erp,
        parameters={},
    )
    response = _registrar_chamada_erp(
        'buscarClientes',
        usuario,
        payload,
        lambda: _executar_operacao_erp(
            configuracao, ERP_CLIENTES_TIMEOUT, 'buscarClientes', payload
        ),
    )
    return _extract_clientes_erp_data(response)


def _buscar_orcamentos_erp(usuario=None):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return [], ['Configure URL, usuario e senha do ERP antes de importar orcamentos.']

    payload = dict(
        user=configuracao.usuario_erp,
        password=configuracao.senha_erp,
        encryption=configuracao.encryption_erp,
        parameters={},
    )
    response = _registrar_chamada_erp(
        'buscarOrcamentos_2',
        usuario,
        payload,
        lambda: _executar_operacao_erp(
            configuracao, ERP_ORCAMENTOS_TIMEOUT, 'buscarOrcamentos_2', payload
        ),
    )
    return _extract_orcamentos_erp_data(response)


def _extract_pedido_erp_data(response):
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return None, [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']

    for record in _iter_erp_pedido_records(serialized_response):
        return {
            'cod_emp': _erp_value_to_text(_get_erp_field(record, 'CodEmp', 'codEmp', 'codemp')),
            'cod_fil': _erp_value_to_text(_get_erp_field(record, 'CodFil', 'codFil', 'codfil')),
            'num_ped': _erp_value_to_text(_get_erp_field(record, 'NumPed', 'numPed', 'numped')),
            'msg_ret': _erp_value_to_text(_get_erp_field(record, 'MsgRet', 'msgRet', 'msgret')),
        }, []

    return None, ['ERP nao retornou dados da geracao do pedido.']


def _erp_positive_int(value):
    try:
        return int(str(value).strip()) > 0
    except (TypeError, ValueError):
        return False


def _pedido_erp_gerado(pedido):
    return all(
        _erp_positive_int(pedido.get(field))
        for field in ('cod_emp', 'cod_fil', 'num_ped')
    )


def _format_pedido_erp_message(pedido):
    return (
        'Geração de Pedido: '
        f'Empresa = {pedido["cod_emp"]}, '
        f'Filial = {pedido["cod_fil"]}, '
        f'Pedido = {pedido["num_ped"]}, '
        f'Mensagem de Retorno = {pedido["msg_ret"]}'
    )


def _extract_adiciona_servico_erp_data(response):
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return '', [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']
    return _erp_value_to_text(_get_erp_field(serialized_response, 'MsgRet', 'msgRet', 'msgret', 'mstRet')), []


def _time_text_to_minutes(value):
    try:
        hours_text, minutes_text = value.split(':', 1)
        hours = int(hours_text)
        minutes = int(minutes_text)
    except (AttributeError, TypeError, ValueError):
        return None
    if hours < 0 or minutes < 0 or minutes > 59:
        return None
    return (hours * 60) + minutes


def _date_to_erp_text(value):
    if hasattr(value, 'strftime'):
        return value.strftime('%d/%m/%Y')
    parsed_value = _parse_date(value)
    return parsed_value.strftime('%d/%m/%Y') if parsed_value else ''


def _time_to_minutes(value):
    if hasattr(value, 'hour') and hasattr(value, 'minute'):
        return (value.hour * 60) + value.minute
    return _time_text_to_minutes(value)


def _build_erp_servico_items(request, orcamento):
    errors = []
    data_apontamento = request.POST.get('data', '').strip()
    data_erp = ''
    servico_id = request.POST.get('servico', '').strip()

    if not data_apontamento:
        errors.append('Informe a data do apontamento antes de enviar ao ERP.')
    else:
        parsed_data_apontamento = _parse_date(data_apontamento)
        if parsed_data_apontamento:
            data_erp = parsed_data_apontamento.strftime('%d/%m/%Y')
        else:
            errors.append('Informe uma data válida antes de enviar ao ERP.')
    if not servico_id:
        errors.append('Selecione um serviço antes de enviar ao ERP.')

    try:
        servico = Servico.objects.get(pk=servico_id) if servico_id else None
    except (Servico.DoesNotExist, ValueError):
        servico = None
        errors.append('Selecione um serviço válido antes de enviar ao ERP.')

    if not orcamento.numero_chamado:
        errors.append('Informe o numero do chamado do orçamento antes de enviar ao ERP.')
    elif not orcamento.numero_chamado.isdigit():
        errors.append('O numero do chamado do orçamento deve conter somente numeros para enviar ao ERP.')

    rows = _build_timer_rows_from_post(request)
    items = []
    for index, row in enumerate(rows, start=1):
        if not row['hora_inicio'] or not row['hora_fim'] or not row['descricao']:
            errors.append(f'Preencha hora início, hora fim e descrição do apontamento {index} antes de enviar ao ERP.')
            continue
        hora_inicio = _time_text_to_minutes(row['hora_inicio'])
        hora_fim = _time_text_to_minutes(row['hora_fim'])
        if hora_inicio is None or hora_fim is None:
            errors.append(f'Informe horas válidas no apontamento {index} antes de enviar ao ERP.')
            continue
        if servico and data_erp and orcamento.numero_chamado and orcamento.numero_chamado.isdigit():
            items.append(
                {
                    'seqIsp': index,
                    'codSer': servico.codigo,
                    'datSer': data_erp,
                    'horIni': hora_inicio,
                    'horFim': hora_fim,
                    'desSer': row['descricao'],
                    'numCha': int(orcamento.numero_chamado),
                    'qtdPed': '1',
                }
            )

    return items, errors


def _build_erp_servico_items_from_registros(registros):
    errors = []
    items = []
    registros = list(registros)
    if not registros:
        return [], ['Nenhum apontamento informado para enviar ao ERP.']

    orcamento = registros[0].orcamento
    if not orcamento.numero_chamado:
        errors.append('Informe o numero do chamado do orçamento antes de enviar ao ERP.')
    elif not orcamento.numero_chamado.isdigit():
        errors.append('O numero do chamado do orçamento deve conter somente numeros para enviar ao ERP.')

    for index, registro in enumerate(registros, start=1):
        data_erp = _date_to_erp_text(registro.data)
        hora_inicio = _time_to_minutes(registro.hora_inicio)
        hora_fim = _time_to_minutes(registro.hora_fim)
        if not registro.servico_id:
            errors.append(f'Selecione um serviço no apontamento {index} antes de enviar ao ERP.')
            continue
        if not data_erp:
            errors.append(f'Informe uma data válida no apontamento {index} antes de enviar ao ERP.')
            continue
        if hora_inicio is None or hora_fim is None:
            errors.append(f'Informe horas válidas no apontamento {index} antes de enviar ao ERP.')
            continue
        if not registro.descricao:
            errors.append(f'Preencha a descrição do apontamento {index} antes de enviar ao ERP.')
            continue
        if orcamento.numero_chamado and orcamento.numero_chamado.isdigit():
            items.append(
                {
                    'seqIsp': index,
                    'codSer': registro.servico.codigo,
                    'datSer': data_erp,
                    'horIni': hora_inicio,
                    'horFim': hora_fim,
                    'desSer': registro.descricao,
                    'numCha': int(orcamento.numero_chamado),
                    'qtdPed': '1',
                }
            )

    return items, errors


def _gerar_pedido_erp(orcamento, user):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return None, ['Configure URL, usuario e senha do ERP antes de enviar ao ERP.']

    profile, _ = UserProfile.objects.get_or_create(user=user)
    if not profile.codigoerp:
        return None, ['Configure o codigo ERP do usuario antes de enviar ao ERP.']

    payload = {
        'user': configuracao.usuario_erp,
        'password': configuracao.senha_erp,
        'encryption': configuracao.encryption_erp,
        'parameters': {
            'numOrc': int(orcamento.codigo),
            'codRep': int(profile.codigoerp),
        },
    }
    _log_erp_payload('novo', payload)
    response = _registrar_chamada_erp(
        'novo',
        user,
        payload,
        lambda: _executar_operacao_erp(configuracao, ERP_CLIENTES_TIMEOUT, 'novo', payload),
    )
    return _extract_pedido_erp_data(response)


def _adicionar_servicos_pedido_erp(pedido, servicos, user=None):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return '', ['Configure URL, usuario e senha do ERP antes de enviar serviços ao ERP.']

    payload = {
        'user': configuracao.usuario_erp,
        'password': configuracao.senha_erp,
        'encryption': configuracao.encryption_erp,
        'parameters': {
            'codEmp': int(pedido['cod_emp']),
            'codFil': int(pedido['cod_fil']),
            'numPed': int(pedido['num_ped']),
            'servico': servicos,
        },
    }
    _log_erp_payload('adicionaServicoApp', payload)
    response = _registrar_chamada_erp(
        'adicionaServicoApp',
        user,
        payload,
        lambda: _executar_operacao_erp(
            configuracao, ERP_CLIENTES_TIMEOUT, 'adicionaServicoApp', payload
        ),
    )
    return _extract_adiciona_servico_erp_data(response)


def _enviar_registros_erp(orcamento, user, registros):
    servicos, servico_errors = _build_erp_servico_items_from_registros(registros)
    if servico_errors:
        return None, servico_errors

    pedido, errors = _gerar_pedido_erp(orcamento, user)
    if errors:
        return None, errors

    pedido_msg = _format_pedido_erp_message(pedido)
    if not _pedido_erp_gerado(pedido):
        return None, [pedido_msg]

    servico_msg = ''
    servico_msg, servico_errors = _adicionar_servicos_pedido_erp(pedido, servicos, user)
    if servico_errors:
        return None, servico_errors
    if servico_msg.upper().startswith('ERRO'):
        return None, [servico_msg]

    return (
        pedido_msg +
        f'{", Retorno Serviços = " + servico_msg if servico_msg else ""}'
    ), []


def _clean_erp_orcamento_hours(value):
    text = _erp_value_to_text(value)
    if not text:
        return Decimal('0')
    try:
        return Decimal(text.replace(',', '.'))
    except InvalidOperation as exc:
        raise ValueError('horas invalidas') from exc


def _extract_orcamentos_erp_data(response):
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return [], [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']

    orcamentos = []
    errors = []
    for record in _iter_erp_orcamento_records(serialized_response):
        codigo = _erp_value_to_text(_get_erp_field(record, 'numOrc', 'numorc'))
        nome = _erp_value_to_text(_get_erp_field(record, 'nomOrc', 'nomorc'))
        codigo_cliente = _erp_value_to_text(_get_erp_field(record, 'codCli', 'codcli'))
        numero_chamado = _erp_value_to_text(_get_erp_field(record, 'numCha', 'numcha'))
        codigo_responsavel = _erp_value_to_text(_get_erp_field(record, 'codRep', 'codrep'))
        try:
            horas = _clean_erp_orcamento_hours(_get_erp_field(record, 'qtdHrs', 'qtdhrs'))
            horas_apontadas = _clean_erp_orcamento_hours(_get_erp_field(record, 'qtdCon', 'qtdcon'))
        except ValueError:
            orcamentos.append(
                {
                    'codigo': codigo,
                    'nome': nome,
                    'codigo_cliente': codigo_cliente,
                    'numero_chamado': numero_chamado,
                    'codigo_responsavel': codigo_responsavel,
                    'horas': None,
                    'horas_apontadas': None,
                    'erro': 'Quantidade de horas invalida.',
                }
            )
            continue
        orcamentos.append(
            {
                'codigo': codigo,
                'nome': nome,
                'codigo_cliente': codigo_cliente,
                'numero_chamado': numero_chamado,
                'codigo_responsavel': codigo_responsavel,
                'horas': horas,
                'horas_apontadas': horas_apontadas,
            }
        )

    if not orcamentos and not errors:
        errors.append('ERP nao retornou orcamentos para importar.')
    return orcamentos, errors


def _extract_servicos_erp_data(response):
    servicos = {}
    errors = []
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return {}, [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']

    for record in _iter_erp_servico_records(serialized_response):
        codigo = _erp_value_to_text(_get_erp_field(record, 'codSer', 'codser'))
        descricao = _erp_value_to_text(_get_erp_field(record, 'desSer', 'desser'))
        if not codigo:
            errors.append('ERP retornou um servico sem codigo.')
            continue
        if not descricao:
            errors.append(f'ERP retornou o servico {codigo} sem descricao.')
            continue
        servicos[codigo] = descricao

    if not servicos and not errors:
        errors.append('ERP nao retornou servicos para importar.')
    return servicos, errors


def _salvar_clientes_data(clientes_data, user):
    created_count = 0
    updated_count = 0
    with transaction.atomic():
        for codigo, nome in clientes_data.items():
            _, created = Cliente.objects.update_or_create(
                Codigo_Cliente=codigo,
                defaults={
                    'Nome_Cliente': nome,
                    'Situacao': Cliente.SITUACAO_ATIVO,
                    'Usuario_Alteracao': user,
                },
            )
            if created:
                created_count += 1
            else:
                updated_count += 1
    return created_count, updated_count


def _buscar_servicos_erp(usuario=None):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return {}, ['Configure URL, usuario e senha do ERP antes de importar servicos.']

    payload = dict(
        user=configuracao.usuario_erp,
        password=configuracao.senha_erp,
        encryption=configuracao.encryption_erp,
        parameters={},
    )
    response = _registrar_chamada_erp(
        'buscarServicos',
        usuario,
        payload,
        lambda: _executar_operacao_erp(
            configuracao, ERP_CLIENTES_TIMEOUT, 'buscarServicos', payload
        ),
    )
    return _extract_servicos_erp_data(response)


def _buscar_servicos_orcamentos_erp(usuario=None):
    configuracao = ConfiguracaoSistema.objects.first()
    if not configuracao or not configuracao.usuario_erp or not configuracao.senha_erp:
        return [], ['Configure URL, usuario e senha do ERP antes de importar ligacoes de servicos.']

    payload = dict(
        user=configuracao.usuario_erp,
        password=configuracao.senha_erp,
        encryption=configuracao.encryption_erp,
        parameters={},
    )
    response = _registrar_chamada_erp(
        'ligacaoServicoOrcamento',
        usuario,
        payload,
        lambda: _executar_operacao_erp(
            configuracao, ERP_CLIENTES_TIMEOUT, 'ligacaoServicoOrcamento', payload
        ),
    )
    return _extract_servicos_orcamentos_erp_data(response)


def _salvar_servicos_data(servicos_data):
    created_count = 0
    updated_count = 0
    with transaction.atomic():
        for codigo, descricao in servicos_data.items():
            _, created = Servico.objects.update_or_create(
                codigo=codigo,
                defaults={'descricao': descricao},
            )
            if created:
                created_count += 1
            else:
                updated_count += 1
    return created_count, updated_count


def _extract_servicos_orcamentos_erp_data(response):
    ligacoes = []
    errors = []
    serialized_response = serialize_object(response)
    erro_execucao = _get_erp_field(serialized_response, 'erroExecucao')
    if erro_execucao:
        return [], [f'ERP retornou erro: {_erp_value_to_text(erro_execucao)}']

    for record in _iter_erp_servico_orcamento_records(serialized_response):
        ligacoes.append(
            {
                'codigo_orcamento': _erp_value_to_text(_get_erp_field(record, 'numOrc', 'numorc')),
                'codigo_servico': _erp_value_to_text(_get_erp_field(record, 'codSer', 'codser')),
            }
        )

    if not ligacoes and not errors:
        errors.append('ERP nao retornou ligacoes de servicos para importar.')
    return ligacoes, errors


def _salvar_servicos_orcamentos_erp(ligacoes_data):
    created_count = 0
    updated_count = 0
    rejected = []
    orcamentos_por_codigo = {orcamento.codigo: orcamento for orcamento in Orcamento.objects.all()}
    servicos_por_codigo = {servico.codigo: servico for servico in Servico.objects.all()}

    with transaction.atomic():
        for item in ligacoes_data:
            codigo_orcamento = item['codigo_orcamento']
            codigo_servico = item['codigo_servico']
            motivos = []
            if not codigo_orcamento:
                motivos.append('Numero do orcamento nao informado.')
            if not codigo_servico:
                motivos.append('Codigo do servico nao informado.')

            orcamento = orcamentos_por_codigo.get(codigo_orcamento)
            servico = servicos_por_codigo.get(codigo_servico)
            if codigo_orcamento and not orcamento:
                motivos.append(f'Orcamento {codigo_orcamento} nao cadastrado.')
            if codigo_servico and not servico:
                motivos.append(f'Servico {codigo_servico} nao cadastrado.')

            if motivos:
                rejected.append(
                    {
                        'codigo': f'{codigo_orcamento or "-"} / {codigo_servico or "-"}',
                        'motivo': ' '.join(motivos),
                    }
                )
                continue

            _, created = OrcamentoServico.objects.get_or_create(orcamento=orcamento, servico=servico)
            if created:
                created_count += 1
            else:
                updated_count += 1

    return created_count, updated_count, rejected


def _salvar_orcamentos_erp(orcamentos_data):
    created_count = 0
    updated_count = 0
    rejected = []

    cliente_por_codigo = {
        cliente.Codigo_Cliente: cliente
        for cliente in Cliente.objects.all()
    }
    usuarios_por_codigo_erp = {
        str(profile.codigoerp): profile.user
        for profile in UserProfile.objects.select_related('user').exclude(codigoerp=0)
    }

    with transaction.atomic():
        codigos_retornados = {item['codigo'] for item in orcamentos_data if item['codigo']}
        Orcamento.objects.filter(ativo=True).exclude(codigo__in=codigos_retornados).update(ativo=False)

        for item in orcamentos_data:
            codigo = item['codigo']
            motivos = []
            if item.get('erro'):
                motivos.append(item['erro'])
            if not codigo:
                motivos.append('Codigo do orcamento nao informado.')
            if codigo and not codigo.isdigit():
                motivos.append('Codigo do orcamento deve conter somente numeros.')
            if item['codigo_cliente'] and not item['codigo_cliente'].isdigit():
                motivos.append('Codigo do cliente deve conter somente numeros.')
            if item['numero_chamado'] and not item['numero_chamado'].isdigit():
                motivos.append('Numero do chamado deve conter somente numeros.')
            if item['codigo_responsavel'] and not item['codigo_responsavel'].isdigit():
                motivos.append('Codigo ERP do responsavel deve conter somente numeros.')

            cliente = cliente_por_codigo.get(item['codigo_cliente'])
            if not item['codigo_cliente']:
                motivos.append('Codigo do cliente nao informado.')
            elif not cliente:
                motivos.append(f'Cliente {item["codigo_cliente"]} nao cadastrado.')

            responsavel = usuarios_por_codigo_erp.get(item['codigo_responsavel'])
            if not item['codigo_responsavel']:
                motivos.append('Codigo ERP do responsavel nao informado.')
            elif not responsavel:
                motivos.append(f'Usuario com codigo ERP {item["codigo_responsavel"]} nao cadastrado.')

            if motivos:
                rejected.append({'codigo': codigo or '-', 'motivo': ' '.join(motivos)})
                continue

            _, created = Orcamento.objects.update_or_create(
                codigo=codigo,
                defaults={
                    'codigo_cliente': cliente.Codigo_Cliente,
                    'nome_cliente': cliente.Nome_Cliente,
                    'numero_chamado': item['numero_chamado'],
                    'nome': item['nome'],
                    'horas': item['horas'],
                    'horas_apontadas': item['horas_apontadas'],
                    'responsavel': responsavel,
                    'pmo': responsavel,
                    'ativo': True,
                },
            )
            if created:
                created_count += 1
            else:
                updated_count += 1

    return created_count, updated_count, rejected

def _validate_orcamentos_import(rows):
    errors = []
    if not rows:
        return [], ['A planilha estÃ¡ vazia.']

    headers = [_normalize_estimativa_text(value) for value in rows[0]]
    if headers != ORCAMENTO_IMPORT_HEADERS:
        return [], [
            'Os cabeÃ§alhos devem estar nesta ordem: orcamento, cliente, chamado, descricao, qtd_horas, pmo.'
        ]

    existing_codes = set(Orcamento.objects.values_list('codigo', flat=True))
    imported_codes = set()
    orcamentos = []
    horas_field = DurationField(required=True, compact_digits=True)
    for row_number, row in enumerate(rows[1:], start=2):
        values = (row + ['', '', '', '', '', ''])[:6]
        if not any(values):
            continue
        codigo, codigo_cliente, numero_chamado, nome, qtd_horas, pmo_text = (
            value.strip() for value in values
        )
        if not codigo:
            errors.append(f'Linha {row_number}: CÃ³digo OrÃ§amento Ã© obrigatÃ³rio.')
            continue
        horas = None
        pmo_user = None
        for label, value in (
            ('CÃ³digo OrÃ§amento', codigo),
            ('CÃ³digo Cliente', codigo_cliente),
            ('NÃºmero do Chamado', numero_chamado),
        ):
            if value and not value.isdigit():
                errors.append(f'Linha {row_number}: {label} deve conter somente nÃºmeros.')
        if not qtd_horas:
            errors.append(f'Linha {row_number}: Quantidade de Horas e obrigatoria.')
        else:
            try:
                horas = _clean_orcamento_import_hours(qtd_horas, horas_field)
            except ValidationError:
                errors.append(f'Linha {row_number}: Quantidade de Horas deve estar no formato HH:MM.')
            else:
                if horas <= 0:
                    errors.append(f'Linha {row_number}: Quantidade de Horas deve ser maior que zero.')
        if not pmo_text:
            errors.append(f'Linha {row_number}: PMO e obrigatorio.')
        else:
            pmo_user = _find_pmo_user(pmo_text)
            if pmo_user is None:
                errors.append(f'Linha {row_number}: PMO "{pmo_text}" nao existe ou nao esta marcado como PMO.')
        if codigo in existing_codes:
            errors.append(f'Linha {row_number}: o orÃ§amento {codigo} jÃ¡ existe na base.')
        if codigo in imported_codes:
            errors.append(f'Linha {row_number}: o orÃ§amento {codigo} estÃ¡ duplicado na planilha.')
        imported_codes.add(codigo)
        orcamentos.append(
            Orcamento(
                codigo=codigo,
                codigo_cliente=codigo_cliente,
                numero_chamado=numero_chamado,
                nome=nome,
                horas=horas or Decimal('0'),
                pmo=pmo_user,
            )
        )
    if not orcamentos and not errors:
        errors.append('A planilha nÃ£o possui orÃ§amentos para importar.')
    return orcamentos, errors


class SidebarContextMixin:
    def get_sidebar_total_today(self):
        total = sum(
            registro.total_horas
            for registro in _base_registros_queryset(self.request.user).filter(data=date.today())
        )
        return _format_decimal_hours(total)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['sidebar_total_today'] = self.get_sidebar_total_today()
        context['orcamentos_ativos'] = Orcamento.objects.filter(ativo=True).order_by('codigo')
        context['is_gp'] = _user_is_gp(self.request.user)
        context['is_gerente_projetos'] = _user_is_project_manager(self.request.user)
        context['is_admin'] = _user_is_admin(self.request.user)
        context['can_view_painel'] = context['is_admin'] or getattr(getattr(self.request.user, 'profile', None), 'is_pmo', False)
        context['is_terceiro'] = _user_is_terceiro(self.request.user)
        context['novas_solicitacoes_count'] = (Solicitacao.objects.filter(
            pmo_usuario=self.request.user, vista_pelo_pmo=False
        ).count() if context['can_view_painel'] else 0)
        context['pendencias_aprovacao_count'] = 0
        if context['is_gp']:
            context['pendencias_aprovacao_count'] = SolicitacaoHoras.objects.filter(
                orcamento__responsavel=self.request.user,
                situacao=SolicitacaoHoras.SITUACAO_AGUARDANDO,
            ).count()
        return context


class AuthenticatedViewMixin(LoginRequiredMixin):
    login_url = 'login'


class RequiredPasswordLoginView(LoginView):
    def get_success_url(self):
        profile, _ = UserProfile.objects.get_or_create(user=self.request.user)
        if profile.must_change_password:
            return reverse('password_change_required')
        return reverse('horas:inicio')


class RequiredPasswordChangeView(AuthenticatedViewMixin, TemplateView):
    template_name = 'registration/required_password_change.html'

    def get_form(self):
        return RequiredPasswordChangeForm(self.request.user, self.request.POST or None)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['form'] = kwargs.get('form') or self.get_form()
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        user = form.save()
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.must_change_password = False
        profile.save(update_fields=['must_change_password'])
        update_session_auth_hash(request, user)
        messages.success(request, 'Senha alterada com sucesso.')
        return redirect(settings.LOGIN_REDIRECT_URL)


class GerenteProjetosRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not _user_is_gp(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class GerenteProjetosCadastroRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not _user_is_project_manager(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class AdministradorRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not _user_is_admin(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class LogsRotinaView(AdministradorRequiredMixin, AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/logs_rotina.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        data_inicial = _parse_date(self.request.GET.get('de'))
        data_final = _parse_date(self.request.GET.get('ate'))
        usuario_id = self.request.GET.get('usuario', '').strip()

        logs = LogRotina.objects.select_related('usuario_requisicao')
        if data_inicial:
            logs = logs.filter(criado_em__date__gte=data_inicial)
        if data_final:
            logs = logs.filter(criado_em__date__lte=data_final)
        if usuario_id.isdigit():
            logs = logs.filter(usuario_requisicao_id=usuario_id)

        paginator = Paginator(logs, 50)
        context.update(
            {
                'section': 'logs_rotina',
                'logs': paginator.get_page(self.request.GET.get('pagina')),
                'usuarios_filtro': User.objects.all().order_by('first_name', 'last_name', 'username'),
                'filtros': {
                    'de': self.request.GET.get('de', ''),
                    'ate': self.request.GET.get('ate', ''),
                    'usuario': usuario_id,
                },
            }
        )
        return context


class AbrirSolicitacaoView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/abrir_solicitacao.html'
    extra_context = {'section': 'abrir_solicitacao'}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault('form', SolicitacaoForm())
        context['solicitacao_orcamentos'] = [
            {'value': item.codigo, 'label': str(item), 'chamado': item.numero_chamado,
             'pmo': item.pmo_nome, 'pmo_usuario': item.pmo_id, 'codigo_cliente': item.codigo_cliente, 'cliente': item.nome_cliente}
            for item in Orcamento.objects.select_related('pmo').order_by('codigo')
        ]
        context['solicitacao_pmos'] = [
            {'value': user.get_full_name() or user.username, 'user_id': user.pk, 'label': f'{user.get_full_name() or user.username} ({user.username})'}
            for user in User.objects.filter(profile__is_pmo=True).order_by('first_name', 'username')
        ]
        context['solicitacao_clientes'] = [
            {'codigo': item.Codigo_Cliente, 'nome': item.Nome_Cliente}
            for item in Cliente.objects.order_by('Codigo_Cliente')
        ]
        return context

    def post(self, request, *args, **kwargs):
        form = SolicitacaoForm(request.POST)
        if form.is_valid():
            solicitacao = form.save(commit=False)
            solicitacao.solicitante = request.user
            solicitacao.save()
            messages.success(request, f'Solicitação #{solicitacao.pk} cadastrada com sucesso.')
            return redirect('horas:abrir_solicitacao')
        return self.render_to_response(self.get_context_data(form=form))



def _painel_solicitacoes(user):
    queryset = Solicitacao.objects.select_related('pmo_usuario')
    if _user_is_admin(user):
        return queryset
    if getattr(getattr(user, 'profile', None), 'is_pmo', False):
        return queryset.filter(pmo_usuario=user)
    return queryset.none()


class PainelView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/painel.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        columns = {status: {'status': status, 'label': label, 'solicitacoes': []}
                   for status, label in Solicitacao.STATUS_CHOICES}
        items = list(_painel_solicitacoes(self.request.user))
        # Mark only requests actually loaded in this panel for their assigned PMO.
        Solicitacao.objects.filter(
            pk__in=[item.pk for item in items], pmo_usuario=self.request.user,
            vista_pelo_pmo=False,
        ).update(vista_pelo_pmo=True)
        context['novas_solicitacoes_count'] = (Solicitacao.objects.filter(
            pmo_usuario=self.request.user, vista_pelo_pmo=False
        ).count() if context['can_view_painel'] else 0)
        for item in items:
            item.painel_form = SolicitacaoPainelForm(instance=item, auto_id=f'id_solicitacao_{item.pk}_%s')
            columns[item.status]['solicitacoes'].append(item)
        context.update(section='painel', colunas=list(columns.values()))
        return context


class PainelSolicitacaoView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/painel_solicitacao.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        item = get_object_or_404(_painel_solicitacoes(self.request.user), pk=self.kwargs['pk'])
        context.update(section='painel', solicitacao=item)
        context.setdefault('form', SolicitacaoPainelForm(instance=item))
        return context

    def post(self, request, *args, **kwargs):
        item = get_object_or_404(_painel_solicitacoes(request.user), pk=kwargs['pk'])
        form = SolicitacaoPainelForm(request.POST, instance=item)
        if form.is_valid():
            # Only these two fields can be changed through the panel.
            item = form.save(commit=False)
            item.save(update_fields=['status', 'situacao'])
            messages.success(request, 'Solicitação atualizada com sucesso.')
            return redirect('horas:painel')
        return self.render_to_response(self.get_context_data(form=form))


class DashboardView(AuthenticatedViewMixin, RedirectView):
    pattern_name = 'horas:inicio'


class InicioView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/inicio.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        agora = timezone.now()
        hoje = timezone.localtime(agora).date() if timezone.is_aware(agora) else agora.date()
        inicio, fim = _month_bounds(hoje)
        folgas = list(_base_folga_feriado_queryset().filter(
            Q(user=self.request.user) | Q(abrangencia_todos=True),
            data_inicio__lte=fim, data_fim__gte=inicio,
        ).order_by('data_inicio', 'data_fim', 'pk'))
        dias_registrados = set(Registro.objects.filter(
            user=self.request.user, data__gte=inicio, data__lt=hoje,
        ).values_list('data', flat=True))
        dias_sem_apontamento = []
        dia = inicio
        while dia < hoje:
            if (dia.weekday() < 5 and dia not in dias_registrados
                    and not any(f.data_inicio <= dia <= f.data_fim for f in folgas)):
                dias_sem_apontamento.append(dia)
            dia += timedelta(days=1)
        context.update({
            'section': 'inicio',
            'hoje': hoje,
            'nome_usuario': self.request.user.get_full_name() or self.request.user.username,
            'folgas_mes': folgas,
            'dias_sem_apontamento': dias_sem_apontamento,
            'inicio_agenda_url': _build_agenda_url(inicio, [self.request.user]),
        })
        return context


class AgendaView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/agenda.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        month_start = _parse_month(self.request.GET.get('mes'))
        selected_users = _agenda_selected_users(self.request)
        selected_user = selected_users[0] if len(selected_users) == 1 else None
        atividades = list(_agenda_list_queryset(self.request, selected_users, month_start))
        folgas_feriados = list(_agenda_folga_feriado_queryset(self.request, selected_users, month_start))
        for atividade in atividades:
            atividade.can_manage = _can_manage_agenda_activity(self.request.user, atividade)
        for folga in folgas_feriados:
            folga.can_manage = folga.criado_por_id == self.request.user.pk

        prev_month, next_month = _month_navigation(month_start)
        context['section'] = 'agenda'
        context['is_gp'] = _user_is_gp(self.request.user)
        context['agenda_compare_mode'] = len(selected_users) > 1
        context['agenda_weeks'] = (
            _build_agenda_calendar(month_start, atividades, selected_users, folgas_feriados) if selected_users else []
        )
        context['agenda_atividades'] = atividades
        context['agenda_folgas_feriados'] = folgas_feriados
        context['agenda_filters'] = _agenda_filter_context(month_start, selected_users)
        context['agenda_url'] = _build_agenda_url(month_start, selected_users)
        context['agenda_prev_url'] = _build_agenda_url(prev_month, selected_users)
        context['agenda_next_url'] = _build_agenda_url(next_month, selected_users)
        context['agenda_create_url'] = _build_agenda_create_url(month_start, selected_users)
        context['agenda_users'] = _agenda_users_for_filter() if context['is_gp'] else []
        context['selected_users'] = selected_users
        context['selected_user_ids'] = {selected_user.pk for selected_user in selected_users}
        context['selected_user'] = selected_user
        context['show_agenda_empty_filter'] = context['is_gp'] and not selected_users
        return context


class MinhasReservasView(
    GerenteProjetosCadastroRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/minhas_reservas.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        hoje = date.today()
        data_inicial = _parse_date(self.request.GET.get('de'))
        data_final = _parse_date(self.request.GET.get('ate'))
        if not data_inicial and not data_final:
            data_inicial, data_final = _month_bounds(hoje.replace(day=1))
        if data_inicial and data_final and data_inicial > data_final:
            messages.error(self.request, 'A data inicial deve ser menor ou igual a data final.')
            data_inicial, data_final = data_final, data_inicial

        usuario_id = self.request.GET.get('usuario', '').strip()
        codigo_cliente = self.request.GET.get('cliente', '').strip()
        orcamento_id = self.request.GET.get('orcamento', '').strip()
        if usuario_id and not usuario_id.isdigit():
            raise Http404
        if orcamento_id and not orcamento_id.isdigit():
            raise Http404

        reservas_base = _base_agenda_queryset().filter(criado_por=self.request.user)
        reservas = reservas_base
        if data_inicial:
            reservas = reservas.filter(data_fim__gte=data_inicial)
        if data_final:
            reservas = reservas.filter(data_inicio__lte=data_final)
        if usuario_id:
            reservas = reservas.filter(user_id=usuario_id)
        if codigo_cliente:
            reservas = reservas.filter(orcamento__codigo_cliente=codigo_cliente)
        if orcamento_id:
            reservas = reservas.filter(orcamento_id=orcamento_id)

        reservas = reservas.order_by('data_inicio', 'user__username', 'hora_inicio', 'titulo', 'pk')
        for reserva in reservas:
            reserva.can_manage = _can_manage_agenda_activity(self.request.user, reserva)

        reservas_ocorrencias = []
        for reserva in reservas:
            primeira_data = max(reserva.data_inicio, data_inicial) if data_inicial else reserva.data_inicio
            ultima_data = min(reserva.data_fim, data_final) if data_final else reserva.data_fim
            data_ocorrencia = primeira_data
            while data_ocorrencia <= ultima_data:
                reservas_ocorrencias.append({'atividade': reserva, 'data': data_ocorrencia})
                data_ocorrencia += timedelta(days=1)

        usuarios = (
            User.objects
            .filter(agenda_atividades__criado_por=self.request.user)
            .distinct()
            .order_by('username')
        )
        codigos_clientes = (
            reservas_base
            .exclude(orcamento__codigo_cliente='')
            .values_list('orcamento__codigo_cliente', flat=True)
            .distinct()
            .order_by('orcamento__codigo_cliente')
        )
        orcamentos = (
            Orcamento.objects
            .filter(agenda_atividades__criado_por=self.request.user)
            .distinct()
            .order_by('codigo')
        )

        month_start = (data_inicial or hoje).replace(day=1)
        prev_month, next_month = _month_navigation(month_start)
        prev_first, prev_last = _month_bounds(prev_month)
        next_first, next_last = _month_bounds(next_month)

        context.update(
            {
                'section': 'minhas_reservas',
                'reservas': reservas,
                'reservas_ocorrencias': reservas_ocorrencias,
                'usuarios_filtro': usuarios,
                'codigos_clientes': codigos_clientes,
                'orcamentos_filtro': orcamentos,
                'filtros': {
                    'de': data_inicial.isoformat() if data_inicial else '',
                    'ate': data_final.isoformat() if data_final else '',
                    'usuario': usuario_id,
                    'cliente': codigo_cliente,
                    'orcamento': orcamento_id,
                },
                'periodo_label': f'{MONTH_LABELS[month_start.month]} de {month_start.year}',
                'periodo_anterior': f'?de={prev_first.isoformat()}&ate={prev_last.isoformat()}',
                'periodo_proximo': f'?de={next_first.isoformat()}&ate={next_last.isoformat()}',
            }
        )
        return context


class AgendaBaseFormView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/agenda_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not hasattr(self, 'month_start'):
            self.month_start = _parse_month(request.GET.get('mes'))
        if not hasattr(self, 'selected_user'):
            self.selected_user = _agenda_selected_user(request)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'agenda'
        context['form'] = kwargs.get('form')
        context['atividade'] = getattr(self, 'atividade', None)
        context['is_gp'] = _user_is_gp(self.request.user)
        context['agenda_back_url'] = _build_agenda_url(self.month_start, self.selected_user)
        servicos_por_orcamento = defaultdict(list)
        for ligacao in OrcamentoServico.objects.select_related('orcamento', 'servico').filter(orcamento__ativo=True):
            servicos_por_orcamento[str(ligacao.orcamento_id)].append(
                {
                    'value': str(ligacao.servico_id),
                    'label': str(ligacao.servico),
                }
            )
        context['servicos_por_orcamento'] = {
            orcamento_id: sorted(servicos, key=lambda item: item['label'])
            for orcamento_id, servicos in servicos_por_orcamento.items()
        }
        return context


class AgendaCreateView(AgendaBaseFormView):
    def get_context_data(self, **kwargs):
        form = kwargs.pop('form', None)
        if form is None:
            initial = {}
            data_param = _parse_date(self.request.GET.get('data'))
            if data_param:
                initial['data_inicio'] = data_param
                initial['data_fim'] = data_param
            usuario_param = self.request.GET.get('usuario')
            if usuario_param:
                try:
                    usuario_id = int(usuario_param)
                except (TypeError, ValueError):
                    usuario_id = None
                if usuario_id and User.objects.filter(pk=usuario_id).exists():
                    initial['user'] = usuario_id
            form = AgendaAtividadeForm(initial=initial, current_user=self.request.user)
        return super().get_context_data(form=form, **kwargs)

    def post(self, request, *args, **kwargs):
        form = AgendaAtividadeForm(request.POST, current_user=request.user)
        if form.is_valid():
            atividade = form.save(commit=False)
            atividade.criado_por = request.user
            if not _user_is_gp(request.user):
                atividade.user = request.user
            atividade.save()
            messages.success(request, 'Atividade adicionada na agenda com sucesso.')
            return redirect(
                _build_agenda_url(
                    atividade.data_inicio.replace(day=1),
                    atividade.user if _user_is_gp(request.user) else request.user,
                )
            )

        messages.error(request, 'Corrija os campos destacados antes de salvar a atividade.')
        return self.render_to_response(self.get_context_data(form=form))


class AgendaUpdateView(AgendaBaseFormView):
    def dispatch(self, request, *args, **kwargs):
        self.atividade = get_object_or_404(_agenda_manage_queryset(request.user), pk=kwargs['pk'])
        self.selected_user = self.atividade.user if _user_is_gp(request.user) else request.user
        self.month_start = self.atividade.data_inicio.replace(day=1)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        form = kwargs.pop('form', None) or AgendaAtividadeForm(instance=self.atividade, current_user=self.request.user)
        return super().get_context_data(form=form, **kwargs)

    def post(self, request, *args, **kwargs):
        form = AgendaAtividadeForm(request.POST, instance=self.atividade, current_user=request.user)
        if form.is_valid():
            atividade = form.save(commit=False)
            if not _user_is_gp(request.user):
                atividade.user = request.user
            atividade.save()
            messages.success(request, 'Atividade da agenda atualizada com sucesso.')
            return redirect(_build_agenda_url(atividade.data_inicio.replace(day=1), atividade.user))

        messages.error(request, 'Corrija os campos destacados antes de salvar a atividade.')
        return self.render_to_response(self.get_context_data(form=form))


@method_decorator(login_required(login_url='login'), name='dispatch')
class AgendaDeleteView(View):
    def post(self, request, pk):
        atividade = get_object_or_404(_agenda_manage_queryset(request.user), pk=pk)
        month_start = atividade.data_inicio.replace(day=1)
        selected_user = atividade.user
        atividade.delete()
        messages.success(request, 'Atividade removida da agenda.')
        return redirect(_build_agenda_url(month_start, selected_user if _user_is_gp(request.user) else request.user))


class FolgasFeriadosView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/folgas_feriados.html'

    def _folgas_queryset(self):
        queryset = _base_folga_feriado_queryset()
        if _user_is_gp(self.request.user):
            return queryset.order_by('-data_inicio', '-data_fim', '-abrangencia_todos', 'user__username', 'descricao')
        return queryset.filter(
            Q(user=self.request.user) | Q(criado_por=self.request.user) | Q(abrangencia_todos=True)
        ).order_by('-data_inicio', '-data_fim', '-abrangencia_todos', 'descricao')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        folga = getattr(self, 'folga', None)
        form = kwargs.get('form') or FolgaFeriadoForm(instance=folga, current_user=self.request.user)
        context['section'] = 'folgas_feriados'
        context['is_gp'] = _user_is_gp(self.request.user)
        context['form'] = form
        context['folga'] = folga
        context['folgas_feriados'] = self._folgas_queryset()
        return context

    def _save_form(self, form):
        folga = form.save(commit=False)
        if form.cleaned_data.get('aplicar_todos') and _user_is_gp(self.request.user):
            folga.user = None
            folga.abrangencia_todos = True
        elif not _user_is_gp(self.request.user):
            folga.user = self.request.user
            folga.abrangencia_todos = False
        elif not folga.abrangencia_todos:
            folga.abrangencia_todos = False

        if not folga.criado_por_id:
            folga.criado_por = self.request.user
        folga.save()
        return 1

    def post(self, request, *args, **kwargs):
        form = FolgaFeriadoForm(request.POST, current_user=request.user)
        if form.is_valid():
            total = self._save_form(form)
            messages.success(request, f'{total} folga/feriado(s) salvo(s) com sucesso.')
            return redirect('horas:folgas_feriados')

        messages.error(request, 'Corrija os campos destacados antes de salvar a folga/feriado.')
        return self.render_to_response(self.get_context_data(form=form))


class FolgaFeriadoUpdateView(FolgasFeriadosView):
    def dispatch(self, request, *args, **kwargs):
        self.folga = get_object_or_404(_folga_feriado_manage_queryset(request.user), pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        form = FolgaFeriadoForm(request.POST, instance=self.folga, current_user=request.user)
        if form.is_valid():
            folga = form.save(commit=False)
            folga.criado_por = self.folga.criado_por
            if self.folga.abrangencia_todos:
                folga.user = None
                folga.abrangencia_todos = True
            elif not _user_is_gp(request.user):
                folga.user = request.user
                folga.abrangencia_todos = False
            else:
                folga.abrangencia_todos = False
            folga.save()
            messages.success(request, 'Folga/feriado atualizado com sucesso.')
            return redirect('horas:folgas_feriados')

        messages.error(request, 'Corrija os campos destacados antes de salvar a folga/feriado.')
        return self.render_to_response(self.get_context_data(form=form))

@method_decorator(login_required(login_url='login'), name='dispatch')
class FolgaFeriadoDeleteView(View):
    def post(self, request, pk):
        folga = get_object_or_404(_base_folga_feriado_queryset(), pk=pk)
        if folga.criado_por_id != request.user.pk:
            messages.error(request, 'Só é possível excluir registros criados pelo próprio usuário.')
            return redirect('horas:folgas_feriados')

        folga.delete()
        messages.success(request, 'Folga/feriado removido com sucesso.')
        return redirect('horas:folgas_feriados')

class TimerView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/timer.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'timer'
        form = kwargs.get('form')
        if form is None:
            initial = {}
            data_inicial = _parse_date(self.request.GET.get('data'))
            orcamento_id = self.request.GET.get('orcamento')
            servico_id = self.request.GET.get('servico')
            if data_inicial:
                initial['data'] = data_inicial
            if orcamento_id and Orcamento.objects.filter(pk=orcamento_id).exists():
                initial['orcamento'] = orcamento_id
            if servico_id and Servico.objects.filter(pk=servico_id).exists():
                initial['servico'] = servico_id
            form = RegistroForm(initial=initial, restrict_servicos_by_orcamento=True)
        context['form'] = form
        context['extra_rows'] = kwargs.get('extra_rows') or []
        context['descricao_max_length'] = REGISTRO_DESCRICAO_MAX_LENGTH
        profile, _ = UserProfile.objects.get_or_create(user=self.request.user)
        context['can_send_erp'] = profile.envia_erp
        servicos_por_orcamento = defaultdict(list)
        for ligacao in OrcamentoServico.objects.select_related('orcamento', 'servico').filter(orcamento__ativo=True):
            servicos_por_orcamento[str(ligacao.orcamento_id)].append(
                {
                    'value': str(ligacao.servico_id),
                    'label': str(ligacao.servico),
                }
            )
        context['servicos_por_orcamento'] = {
            orcamento_id: sorted(servicos, key=lambda item: item['label'])
            for orcamento_id, servicos in servicos_por_orcamento.items()
        }
        return context

    def _render_enviar_erp_error(self, request):
        form = RegistroForm(
            initial={
                'data': request.POST.get('data', ''),
                'orcamento': request.POST.get('orcamento', ''),
                'fase': request.POST.get('fase', ''),
                'servico': request.POST.get('servico', ''),
                'hora_inicio': request.POST.get('hora_inicio', ''),
                'hora_fim': request.POST.get('hora_fim', ''),
                'descricao': request.POST.get('descricao', ''),
            },
            restrict_servicos_by_orcamento=True,
        )
        return self.render_to_response(
            self.get_context_data(
                form=form,
                extra_rows=_build_timer_rows_from_post(request)[1:],
            )
        )

    def post(self, request, *args, **kwargs):
        submission_mode = request.POST.get('submission_mode', 'manual')
        if submission_mode == 'enviar_erp':
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            if not profile.envia_erp:
                raise PermissionDenied

            orcamento_id = request.POST.get('orcamento')
            if not orcamento_id:
                messages.error(request, 'Selecione um orçamento antes de enviar ao ERP.', extra_tags=TIMER_ERP_MESSAGE_TAG)
                return self._render_enviar_erp_error(request)

            try:
                orcamento = Orcamento.objects.get(pk=orcamento_id)
            except (Orcamento.DoesNotExist, ValueError):
                messages.error(request, 'Selecione um orçamento válido antes de enviar ao ERP.', extra_tags=TIMER_ERP_MESSAGE_TAG)
                return self._render_enviar_erp_error(request)
            row_forms = _build_registro_forms_from_timer_post(request)
            if not row_forms or not all(form.is_valid() for form in row_forms):
                form = row_forms[0] if row_forms else RegistroForm(request.POST)
                messages.error(request, 'Corrija os campos destacados antes de enviar ao ERP.', extra_tags=TIMER_ERP_MESSAGE_TAG)
                return self.render_to_response(
                    self.get_context_data(form=form, extra_rows=_build_timer_rows_from_post(request)[1:])
                )

            try:
                registros_preview = []
                for form in row_forms:
                    registro = form.save(commit=False)
                    registro.user = request.user
                    registros_preview.append(registro)
                mensagem_erp, errors = _enviar_registros_erp(orcamento, request.user, registros_preview)
            except Exception as exc:
                logger.exception('Erro ao gerar pedido no ERP: %s', exc)
                messages.error(
                    request,
                    'Nao foi possivel gerar o pedido no ERP. Tente novamente mais tarde.',
                    extra_tags=TIMER_ERP_MESSAGE_TAG,
                )
                return self._render_enviar_erp_error(request)

            if errors:
                for error in errors:
                    messages.error(request, error, extra_tags=TIMER_ERP_MESSAGE_TAG)
                return self._render_enviar_erp_error(request)

            try:
                _save_registro_forms(row_forms, request.user, processado=Registro.PROCESSADO_SIM)
            except ValidationError as exc:
                _add_model_validation_to_form(row_forms[0], exc)
                messages.error(request, 'Nao foi possivel salvar o apontamento no app.', extra_tags=TIMER_ERP_MESSAGE_TAG)
                return self.render_to_response(
                    self.get_context_data(form=row_forms[0], extra_rows=_build_timer_rows_from_post(request)[1:])
                )

            messages.success(
                request,
                mensagem_erp,
                extra_tags=TIMER_ERP_MESSAGE_TAG,
            )
            return redirect('horas:timer')

        if submission_mode == 'timer':
            form = RegistroForm(request.POST, restrict_servicos_by_orcamento=True)
            if form.is_valid():
                registro = form.save(commit=False)
                registro.user = request.user
                try:
                    registro.save()
                except ValidationError as exc:
                    _add_model_validation_to_form(form, exc)
                else:
                    messages.success(request, 'Registro salvo com sucesso.')
                    return redirect('horas:timer')

            messages.error(request, 'Corrija os campos destacados antes de salvar.')
            return self.render_to_response(self.get_context_data(form=form))

        rows = _build_timer_rows_from_post(request)
        extra_rows = rows[1:]
        row_forms = _build_registro_forms_from_timer_post(request)

        if row_forms and all(form.is_valid() for form in row_forms):
            try:
                _save_registro_forms(row_forms, request.user)
            except ValidationError as exc:
                _add_model_validation_to_form(row_forms[0], exc)
            else:
                quantidade = len(row_forms)
                messages.success(
                    request,
                    f'{quantidade} registro{"s" if quantidade != 1 else ""} salvo{"s" if quantidade != 1 else ""} com sucesso.',
                )
                return redirect('horas:timer')

        form = row_forms[0] if row_forms else RegistroForm(request.POST, restrict_servicos_by_orcamento=True)
        messages.error(request, 'Corrija os campos destacados antes de salvar.')
        return self.render_to_response(self.get_context_data(form=form, extra_rows=extra_rows))


class RegistrosView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/registros.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        registros, data_inicial, data_final, orcamento_id, usuario_id = _filter_registros(
            self.request,
            allow_usuario_filter=True,
        )
        can_filter_usuario = _user_can_export_csv(self.request.user)
        profile, _ = UserProfile.objects.get_or_create(user=self.request.user)
        can_processar_registro = can_filter_usuario and profile.envia_erp
        context['section'] = 'registros'
        context['registros'] = registros
        context['usuarios_filtro'] = User.objects.order_by('username') if can_filter_usuario else []
        context['can_filter_usuario'] = can_filter_usuario
        context['can_processar_registro'] = can_processar_registro
        context['filtros'] = {
            'de': data_inicial.isoformat() if data_inicial else '',
            'ate': data_final.isoformat() if data_final else '',
            'orcamento': orcamento_id or '',
            'usuario': usuario_id or '',
        }
        context['query_string'] = _query_string(self.request)
        return context


class EstimativasView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/estimativas.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        estimativas_queryset, filtros = _filter_estimativas(self.request)
        estimativas = list(estimativas_queryset)
        context['section'] = 'estimativas'
        context['estimativas'] = estimativas
        context['filtros'] = filtros
        context['total_estimativas'] = len(estimativas)
        return context


class EstimativaCreateView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/estimativa_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'estimativas'
        context['estimativa'] = None
        context['form'] = kwargs.get('form') or EstimativaForm()
        context['formset'] = kwargs.get('formset') or EstimativaItemCreateFormSet()
        return context

    def post(self, request, *args, **kwargs):
        form = EstimativaForm(request.POST)
        formset = EstimativaItemFormSet(request.POST)
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                estimativa = form.save(commit=False)
                estimativa.user = request.user
                estimativa.save()
                formset.instance = estimativa
                _save_estimativa_formset(formset)
            messages.success(request, 'Estimativa criada com sucesso.')
            return redirect('horas:estimativas')

        messages.error(request, 'Corrija os campos destacados antes de salvar a estimativa.')
        return self.render_to_response(self.get_context_data(form=form, formset=formset))


class EstimativaUpdateView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/estimativa_form.html'

    def dispatch(self, request, *args, **kwargs):
        self.estimativa = get_object_or_404(_base_estimativas_queryset(request.user), pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'estimativas'
        context['estimativa'] = self.estimativa
        context['form'] = kwargs.get('form') or EstimativaForm(instance=self.estimativa)
        context['formset'] = kwargs.get('formset') or EstimativaItemFormSet(instance=self.estimativa)
        return context

    def post(self, request, *args, **kwargs):
        form = EstimativaForm(request.POST, instance=self.estimativa)
        formset = EstimativaItemFormSet(request.POST, instance=self.estimativa)
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                form.save()
                _save_estimativa_formset(formset)
            messages.success(request, 'Estimativa atualizada com sucesso.')
            return redirect('horas:estimativas')

        messages.error(request, 'Corrija os campos destacados antes de salvar a estimativa.')
        return self.render_to_response(self.get_context_data(form=form, formset=formset))


@method_decorator(login_required(login_url='login'), name='dispatch')
class EstimativaDeleteView(View):
    def post(self, request, pk):
        estimativa = get_object_or_404(_base_estimativas_queryset(request.user), pk=pk)
        estimativa.delete()
        messages.success(request, 'Estimativa removida.')
        return redirect('horas:estimativas')


class RegistroUpdateView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/registro_form.html'

    def dispatch(self, request, *args, **kwargs):
        self.registro = get_object_or_404(_base_registros_queryset(request.user), pk=kwargs['pk'])
        if self.registro.processado == Registro.PROCESSADO_SIM:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'registros'
        context['registro'] = self.registro
        context['form'] = kwargs.get('form') or RegistroForm(instance=self.registro)
        context['query_string'] = _query_string(self.request)
        return context

    def post(self, request, *args, **kwargs):
        form = RegistroForm(request.POST, instance=self.registro)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.user = request.user
            try:
                registro.save()
            except ValidationError as exc:
                _add_model_validation_to_form(form, exc)
            else:
                messages.success(request, 'Registro atualizado com sucesso.')
                destino = reverse('horas:registros')
                query = _query_string(request)
                if query:
                    destino = f'{destino}?{query}'
                return redirect(destino)

        messages.error(request, 'Corrija os campos destacados antes de salvar.')
        return self.render_to_response(self.get_context_data(form=form))


@method_decorator(login_required(login_url='login'), name='dispatch')
class RegistroDeleteView(View):
    def post(self, request, pk):
        registro = get_object_or_404(_base_registros_queryset(request.user), pk=pk)
        if registro.processado == Registro.PROCESSADO_SIM:
            raise PermissionDenied
        registro.delete()
        messages.success(request, 'Registro removido.')
        query = _query_string(request)
        destino = reverse('horas:registros')
        if query:
            destino = f'{destino}?{query}'
        return redirect(destino)


@method_decorator(login_required(login_url='login'), name='dispatch')
class RegistroProcessarView(View):
    def post(self, request, pk):
        if not _user_can_export_csv(request.user):
            raise PermissionDenied
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        if not profile.envia_erp:
            raise PermissionDenied
        registro = get_object_or_404(_base_registros_queryset(request.user, include_all_users=True), pk=pk)
        if registro.processado == Registro.PROCESSADO_SIM:
            raise PermissionDenied

        query = _query_string(request)
        destino = reverse('horas:registros')
        if query:
            destino = f'{destino}?{query}'

        try:
            mensagem_erp, errors = _enviar_registros_erp(registro.orcamento, registro.user, [registro])
        except Exception as exc:
            logger.exception('Erro ao enviar registro ao ERP: %s', exc)
            messages.error(
                request,
                'Nao foi possivel enviar o registro ao ERP. Tente novamente mais tarde.',
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return redirect(destino)

        if errors:
            for error in errors:
                messages.error(request, error, extra_tags=ERP_MODAL_MESSAGE_TAG)
            return redirect(destino)

        registro.processado = Registro.PROCESSADO_SIM
        registro.processado_por = request.user
        registro.save(update_fields=['processado', 'processado_por', 'atualizado_em'])
        messages.success(request, mensagem_erp, extra_tags=ERP_MODAL_MESSAGE_TAG)
        return redirect(destino)


def _resumo_por_orcamento(registros):
    por_orcamento = defaultdict(lambda: {'count': 0, 'hours': 0, 'codigo': '', 'nome': ''})
    for registro in registros:
        item = por_orcamento[registro.orcamento_id]
        item['codigo'] = registro.orcamento.codigo
        item['nome'] = registro.orcamento.nome
        item['count'] += 1
        item['hours'] += registro.total_horas

    detalhes = sorted(por_orcamento.values(), key=lambda item: item['hours'], reverse=True)
    for item in detalhes:
        item['total_formatado'] = _format_decimal_hours(item['hours'])
    return detalhes


class ResumoView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/resumo.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        registros, data_inicial, data_final, _, usuario_id = _filter_registros(
            self.request,
            allow_usuario_filter=True,
            usuario_filter_permission=_user_is_gp,
        )
        can_filter_usuario = _user_is_gp(self.request.user)
        registros_list = list(registros)
        total_horas = sum(registro.total_horas for registro in registros_list)
        dias_trabalhados = len({registro.data for registro in registros_list})
        media_diaria = total_horas / dias_trabalhados if dias_trabalhados else 0

        context['section'] = 'resumo'
        context['stats'] = [
            ('Total no período', _format_decimal_hours(total_horas)),
            ('Registros', len(registros_list)),
            ('Dias trabalhados', dias_trabalhados),
            ('Média por dia', _format_decimal_hours(media_diaria)),
        ]
        context['detalhes_orcamento'] = _resumo_por_orcamento(registros_list)
        context['usuarios_filtro'] = User.objects.order_by('username') if can_filter_usuario else []
        context['can_filter_usuario'] = can_filter_usuario
        context['filtros'] = {
            'de': data_inicial.isoformat() if data_inicial else '',
            'ate': data_final.isoformat() if data_final else '',
            'usuario': usuario_id or '',
        }
        return context


@login_required
def exportar_resumo_pdf(request):
    registros, data_inicial, data_final, _, _ = _filter_registros(
        request,
        allow_usuario_filter=True,
        usuario_filter_permission=_user_is_gp,
    )
    detalhes = _resumo_por_orcamento(registros)
    buffer = BytesIO()
    documento = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=32, leftMargin=32, topMargin=36, bottomMargin=36,
    )
    titulo = ParagraphStyle(
        'titulo', fontName='Helvetica-Bold', fontSize=16, leading=20,
        textColor=colors.HexColor('#23334A'),
    )
    texto = ParagraphStyle(
        'texto', fontName='Helvetica', fontSize=9, leading=13,
        textColor=colors.HexColor('#40516A'),
    )
    cabecalho = ParagraphStyle('cabecalho', parent=texto, fontName='Helvetica-Bold', fontSize=8)
    periodo = (
        f"De {data_inicial:%d/%m/%Y}" if data_inicial else 'Início: não informado'
    ) + '  |  ' + (
        f"Até {data_final:%d/%m/%Y}" if data_final else 'Fim: não informado'
    )
    linhas = [[Paragraph(label, cabecalho) for label in ('Orçamento', 'Nome', 'Registros', 'Total horas')]]
    for item in detalhes:
        linhas.append([
            Paragraph(escape(str(item['codigo'])), texto),
            Paragraph(escape(item['nome'] or '-'), texto),
            str(item['count']),
            item['total_formatado'],
        ])
    if not detalhes:
        linhas.append(['', Paragraph('Nenhum dado no período.', texto), '', ''])
    linhas.append(['', '', '', _format_decimal_hours(sum(item['hours'] for item in detalhes))])

    tabela = Table(linhas, colWidths=[90, 260, 75, 106], repeatRows=1, hAlign='LEFT')
    tabela.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#EAF0F6')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F6F9FC')]),
        ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor('#23334A')),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 9),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LINEBELOW', (0, 0), (-1, 0), 0.5, colors.HexColor('#CAD5E2')),
        ('LEFTPADDING', (0, 0), (-1, -1), 9),
        ('RIGHTPADDING', (0, 0), (-1, -1), 9),
        ('TOPPADDING', (0, 0), (-1, -1), 9),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 9),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#EAF0F6')),
        ('LINEABOVE', (0, -1), (-1, -1), 0.5, colors.HexColor('#CAD5E2')),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
    ]))
    documento.build([
        Paragraph('Resumo por orçamento', titulo),
        Spacer(1, 8),
        Paragraph(periodo, texto),
        Spacer(1, 18),
        tabela,
    ])
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="resumo_orcamentos.pdf"'
    return response


class SolicitacoesHorasView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/solicitacoes_horas.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'solicitacoes_horas'
        context['form'] = kwargs.get('form') or SolicitacaoHorasForm()
        context['solicitacoes'] = SolicitacaoHoras.objects.select_related(
            'orcamento',
            'orcamento__responsavel',
            'decidido_por',
        ).filter(solicitante=self.request.user)
        return context

    def post(self, request, *args, **kwargs):
        form = SolicitacaoHorasForm(request.POST)
        if form.is_valid():
            solicitacao = form.save(commit=False)
            solicitacao.solicitante = request.user
            solicitacao.save()
            messages.success(
                request,
                f'Solicitação {solicitacao.numero_solicitacao} enviada para aprovação.',
            )
            return redirect('horas:solicitacoes_horas')

        messages.error(request, 'Corrija os campos destacados antes de enviar a solicitação.')
        return self.render_to_response(self.get_context_data(form=form))


class SolicitacoesHorasPendentesView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/solicitacoes_horas_pendentes.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'solicitacoes_horas_pendentes'
        solicitacoes = SolicitacaoHoras.objects.select_related(
            'solicitante',
            'orcamento',
            'decidido_por',
        ).filter(orcamento__responsavel=self.request.user)
        context['solicitacoes_pendentes'] = solicitacoes.filter(
            situacao=SolicitacaoHoras.SITUACAO_AGUARDANDO
        )
        context['solicitacoes_processadas'] = solicitacoes.exclude(
            situacao=SolicitacaoHoras.SITUACAO_AGUARDANDO
        )
        return context


class SolicitacaoHorasDecisaoView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    View,
):
    def post(self, request, pk):
        decisao = request.POST.get('decisao')
        observacao = request.POST.get(
            'observacao',
            request.POST.get('motivo_reprovacao', ''),
        ).strip()

        with transaction.atomic():
            solicitacao = get_object_or_404(
                SolicitacaoHoras.objects.select_for_update().select_related('orcamento'),
                pk=pk,
                orcamento__responsavel=request.user,
            )
            if solicitacao.situacao != SolicitacaoHoras.SITUACAO_AGUARDANDO:
                messages.warning(request, 'Esta solicitação já foi processada.')
                return redirect('horas:solicitacoes_horas_pendentes')

            if decisao == 'aprovar':
                solicitacao.situacao = SolicitacaoHoras.SITUACAO_APROVADO
                solicitacao.motivo_reprovacao = observacao
                mensagem = 'Solicitação aprovada.'
            elif decisao == 'reprovar':
                if not observacao:
                    messages.error(request, 'Informe a observação para reprovar a solicitação.')
                    return redirect('horas:solicitacoes_horas_pendentes')
                solicitacao.situacao = SolicitacaoHoras.SITUACAO_REPROVADO
                solicitacao.motivo_reprovacao = observacao
                mensagem = 'Solicitação reprovada.'
            else:
                messages.error(request, 'Decisão inválida.')
                return redirect('horas:solicitacoes_horas_pendentes')

            solicitacao.decidido_por = request.user
            solicitacao.decidido_em = timezone.now()
            solicitacao.save(
                update_fields=[
                    'situacao',
                    'motivo_reprovacao',
                    'decidido_por',
                    'decidido_em',
                ]
            )

        messages.success(request, mensagem)
        return redirect('horas:solicitacoes_horas_pendentes')


class ConfiguracoesView(
    AdministradorRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/configuracoes.html'

    def get_configuracao(self):
        configuracao = ConfiguracaoSistema.objects.first()
        if configuracao:
            return configuracao
        return ConfiguracaoSistema(url_erp='https://wsadmin.magnus.com.br', encryption_erp=0)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        configuracao = kwargs.get('configuracao') or self.get_configuracao()
        context['section'] = 'configuracoes'
        context['configuracao'] = configuracao if configuracao.pk else None
        context['form'] = kwargs.get('form') or ConfiguracaoSistemaForm(instance=configuracao)
        return context

    def post(self, request, *args, **kwargs):
        configuracao = ConfiguracaoSistema.objects.first()
        form = ConfiguracaoSistemaForm(request.POST, instance=configuracao)
        if form.is_valid():
            configuracao = form.save(commit=False)
            configuracao.encryption_erp = 0
            configuracao.save()
            messages.success(request, 'Configuracoes salvas com sucesso.')
            return redirect('horas:configuracoes')

        messages.error(request, 'Corrija os campos destacados antes de salvar as configuracoes.')
        return self.render_to_response(self.get_context_data(form=form, configuracao=configuracao))



class ClientesView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/clientes.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filtro_codigo = self.request.GET.get('codigo', '').strip()
        filtro_nome = self.request.GET.get('nome', '').strip()
        clientes = Cliente.objects.select_related('Usuario_Alteracao').order_by('Codigo_Cliente')
        if filtro_codigo:
            clientes = clientes.filter(Codigo_Cliente__icontains=filtro_codigo)
        if filtro_nome:
            clientes = clientes.filter(Nome_Cliente__icontains=filtro_nome)
        context['section'] = 'clientes'
        context['form'] = kwargs.get('form') or ClienteForm()
        context['import_form'] = kwargs.get('import_form') or ClienteImportForm()
        context['import_errors'] = kwargs.get('import_errors') or []
        context['clientes'] = clientes
        context['filtros_clientes'] = {
            'codigo': filtro_codigo,
            'nome': filtro_nome,
        }
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'importar_erp':
            try:
                clientes_data, import_errors = _buscar_clientes_erp(request.user)
            except Exception as exc:
                logger.exception('Erro ao consultar clientes no ERP: %s', exc)
                messages.error(
                    request,
                    'Nao foi possivel consultar os clientes no ERP. Tente novamente mais tarde.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return redirect('horas:clientes')

            if import_errors:
                messages.error(
                    request,
                    'ERP retornou dados invalidos e nenhum cliente foi importado.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return self.render_to_response(self.get_context_data(import_errors=import_errors))

            created_count, updated_count = _salvar_clientes_data(clientes_data, request.user)
            messages.success(
                request,
                (
                    'Importacao do ERP concluida: '
                    f'{created_count} cliente(s) criado(s) e {updated_count} atualizado(s) com sucesso.'
                ),
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return redirect('horas:clientes')

        if request.POST.get('action') == 'importar':
            import_form = ClienteImportForm(request.POST, request.FILES)
            if import_form.is_valid():
                try:
                    rows = _read_orcamentos_xlsx(import_form.cleaned_data['arquivo'])
                    clientes_data, import_errors = _validate_clientes_import(rows)
                except ValueError as exc:
                    import_errors = [str(exc)]
                    clientes_data = {}
                if not import_errors:
                    created_count, updated_count = _salvar_clientes_data(clientes_data, request.user)
                    messages.success(
                        request,
                        f'{created_count} cliente(s) criado(s) e {updated_count} atualizado(s) com sucesso.',
                    )
                    return redirect('horas:clientes')
                messages.error(request, 'A planilha possui erros e nenhum cliente foi importado.')
                return self.render_to_response(
                    self.get_context_data(import_form=import_form, import_errors=import_errors)
                )
            messages.error(request, 'Selecione uma planilha XLSX valida.')
            return self.render_to_response(self.get_context_data(import_form=import_form))

        form = ClienteForm(request.POST)
        if form.is_valid():
            form.save(user=request.user)
            messages.success(request, 'Cliente adicionado com sucesso.')
            return redirect('horas:clientes')

        messages.error(request, 'Corrija os campos destacados antes de adicionar o cliente.')
        return self.render_to_response(self.get_context_data(form=form))



class ClienteUpdateView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/cliente_form.html'

    def dispatch(self, request, *args, **kwargs):
        self.cliente = get_object_or_404(Cliente, pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'clientes'
        context['cliente'] = self.cliente
        context['form'] = kwargs.get('form') or ClienteEditForm(instance=self.cliente)
        return context

    def post(self, request, *args, **kwargs):
        form = ClienteEditForm(request.POST, instance=self.cliente)
        if form.is_valid():
            form.save(user=request.user)
            messages.success(request, 'Cliente atualizado com sucesso.')
            return redirect('horas:clientes')

        messages.error(request, 'Corrija os campos destacados antes de salvar o cliente.')
        return self.render_to_response(self.get_context_data(form=form))


class OrcamentosView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/orcamentos.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filtro_codigo = self.request.GET.get('codigo', '').strip()
        filtro_descricao = self.request.GET.get('descricao', '').strip()
        orcamentos = Orcamento.objects.select_related('responsavel', 'pmo').order_by('codigo')
        if filtro_codigo:
            orcamentos = orcamentos.filter(codigo__icontains=filtro_codigo)
        if filtro_descricao:
            orcamentos = orcamentos.filter(nome__icontains=filtro_descricao)
        context['section'] = 'orcamentos'
        context['form'] = kwargs.get('form') or OrcamentoForm()
        context['import_form'] = kwargs.get('import_form') or OrcamentoImportForm()
        context['import_errors'] = kwargs.get('import_errors') or []
        context['erp_import_rejections'] = kwargs.get('erp_import_rejections') or []
        context['orcamentos'] = orcamentos
        context['filtros_orcamentos'] = {
            'codigo': filtro_codigo,
            'descricao': filtro_descricao,
        }
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'importar_erp':
            try:
                orcamentos_data, import_errors = _buscar_orcamentos_erp(request.user)
            except Exception as exc:
                logger.exception('Erro ao consultar orcamentos no ERP: %s', exc)
                messages.error(
                    request,
                    'Nao foi possivel consultar os orcamentos no ERP. Tente novamente mais tarde.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return redirect('horas:orcamentos')

            if import_errors:
                messages.error(
                    request,
                    'ERP retornou dados invalidos e nenhum orcamento foi importado.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return self.render_to_response(self.get_context_data(erp_import_rejections=[
                    {'codigo': '-', 'motivo': error} for error in import_errors
                ]))

            created_count, updated_count, rejected = _salvar_orcamentos_erp(orcamentos_data)
            messages.success(
                request,
                (
                    'Importacao do ERP concluida: '
                    f'{created_count} orcamento(s) criado(s) e {updated_count} atualizado(s) com sucesso.'
                ),
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            if rejected:
                messages.warning(
                    request,
                    f'{len(rejected)} orcamento(s) nao foram importado(s). Consulte os motivos na tela.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return self.render_to_response(self.get_context_data(erp_import_rejections=rejected))
            return redirect('horas:orcamentos')

        if request.POST.get('action') == 'importar':
            import_form = OrcamentoImportForm(request.POST, request.FILES)
            if import_form.is_valid():
                try:
                    rows = _read_orcamentos_xlsx(import_form.cleaned_data['arquivo'])
                    orcamentos, import_errors = _validate_orcamentos_import(rows)
                except ValueError as exc:
                    import_errors = [str(exc)]
                    orcamentos = []
                if not import_errors:
                    for orcamento in orcamentos:
                        orcamento.responsavel = request.user
                    with transaction.atomic():
                        Orcamento.objects.bulk_create(orcamentos)
                    messages.success(request, f'{len(orcamentos)} orçamento(s) importado(s) com sucesso.')
                    return redirect('horas:orcamentos')
                messages.error(request, 'A planilha possui erros e nenhum orçamento foi importado.')
                return self.render_to_response(
                    self.get_context_data(import_form=import_form, import_errors=import_errors)
                )
            messages.error(request, 'Selecione uma planilha XLSX válida.')
            return self.render_to_response(self.get_context_data(import_form=import_form))

        form = OrcamentoForm(request.POST)
        if form.is_valid():
            orcamento = form.save(commit=False)
            orcamento.responsavel = request.user
            orcamento.save()
            messages.success(request, 'Orçamento adicionado com sucesso.')
            return redirect('horas:orcamentos')

        messages.error(request, 'Corrija os campos destacados antes de adicionar o orçamento.')
        return self.render_to_response(self.get_context_data(form=form))


class OrcamentoUpdateView(
    GerenteProjetosRequiredMixin,
    AuthenticatedViewMixin,
    SidebarContextMixin,
    TemplateView,
):
    template_name = 'horas/orcamento_form.html'

    def dispatch(self, request, *args, **kwargs):
        queryset = Orcamento.objects.select_related('responsavel', 'pmo')
        if not _user_is_admin(request.user):
            queryset = queryset.filter(responsavel=request.user)
        self.orcamento = get_object_or_404(queryset, pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'orcamentos'
        context['orcamento'] = self.orcamento
        context['form'] = kwargs.get('form') or OrcamentoForm(instance=self.orcamento)
        return context

    def post(self, request, *args, **kwargs):
        form = OrcamentoForm(request.POST, instance=self.orcamento)
        if form.is_valid():
            form.save()
            messages.success(request, 'Orçamento atualizado com sucesso.')
            return redirect('horas:orcamentos')

        messages.error(request, 'Corrija os campos destacados antes de salvar o orçamento.')
        return self.render_to_response(self.get_context_data(form=form))


class FasesView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/fases.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'fases'
        context['form'] = kwargs.get('form') or FaseForm()
        context['fases'] = Fase.objects.order_by('codigo')
        return context

    def post(self, request, *args, **kwargs):
        form = FaseForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Fase adicionada com sucesso.')
            return redirect('horas:fases')

        messages.error(request, 'Corrija os campos destacados antes de adicionar a fase.')
        return self.render_to_response(self.get_context_data(form=form))


class ServicosView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/servicos.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['section'] = 'servicos'
        context['form'] = kwargs.get('form') or ServicoForm()
        context['import_errors'] = kwargs.get('import_errors') or []
        context['servicos'] = Servico.objects.order_by('codigo')
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'importar_erp':
            try:
                servicos_data, import_errors = _buscar_servicos_erp(request.user)
            except Exception as exc:
                logger.exception('Erro ao consultar servicos no ERP: %s', exc)
                messages.error(
                    request,
                    'Nao foi possivel consultar os servicos no ERP. Tente novamente mais tarde.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return redirect('horas:servicos')

            if import_errors:
                messages.error(
                    request,
                    'ERP retornou dados invalidos e nenhum servico foi importado.',
                    extra_tags=ERP_MODAL_MESSAGE_TAG,
                )
                return self.render_to_response(self.get_context_data(import_errors=import_errors))

            created_count, updated_count = _salvar_servicos_data(servicos_data)
            messages.success(
                request,
                (
                    'Importacao do ERP concluida: '
                    f'{created_count} servico(s) criado(s) e {updated_count} atualizado(s) com sucesso.'
                ),
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return redirect('horas:servicos')

        form = ServicoForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Serviço adicionado com sucesso.')
            return redirect('horas:servicos')

        messages.error(request, 'Corrija os campos destacados antes de adicionar o serviço.')
        return self.render_to_response(self.get_context_data(form=form))


class ServicoOrcamentoView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/servico_orcamento.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        orcamento_id = (kwargs.get('selected_orcamento_id') or self.request.GET.get('orcamento', '')).strip()
        orcamentos = Orcamento.objects.filter(ativo=True).order_by('codigo')
        selected_orcamento = None
        servicos_vinculados = OrcamentoServico.objects.none()
        if orcamento_id:
            selected_orcamento = Orcamento.objects.filter(pk=orcamento_id).first()
            if selected_orcamento:
                servicos_vinculados = selected_orcamento.servicos_vinculados.select_related('servico').order_by(
                    'servico__codigo'
                )
        context['section'] = 'servico_orcamento'
        context['orcamentos'] = orcamentos
        context['selected_orcamento'] = selected_orcamento
        context['selected_orcamento_id'] = orcamento_id
        context['servicos_vinculados'] = servicos_vinculados
        context['erp_import_rejections'] = kwargs.get('erp_import_rejections') or []
        return context

    def post(self, request, *args, **kwargs):
        orcamento_id = request.POST.get('orcamento', '').strip()
        try:
            ligacoes_data, import_errors = _buscar_servicos_orcamentos_erp(request.user)
        except Exception as exc:
            logger.exception('Erro ao consultar ligacoes de servico x orcamento no ERP: %s', exc)
            messages.error(
                request,
                'Nao foi possivel consultar as ligacoes no ERP. Tente novamente mais tarde.',
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return redirect('horas:servico_orcamento')

        if import_errors:
            messages.error(
                request,
                'ERP retornou dados invalidos e nenhuma ligacao foi importada.',
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return self.render_to_response(
                self.get_context_data(
                    selected_orcamento_id=orcamento_id,
                    erp_import_rejections=[{'codigo': '-', 'motivo': error} for error in import_errors]
                )
            )

        created_count, updated_count, rejected = _salvar_servicos_orcamentos_erp(ligacoes_data)
        messages.success(
            request,
            (
                'Importacao do ERP concluida: '
                f'{created_count} ligacao(oes) criada(s) e {updated_count} atualizada(s) com sucesso.'
            ),
            extra_tags=ERP_MODAL_MESSAGE_TAG,
        )
        if rejected:
            messages.warning(
                request,
                f'{len(rejected)} ligacao(oes) nao foram atualizada(s). Consulte os motivos na tela.',
                extra_tags=ERP_MODAL_MESSAGE_TAG,
            )
            return self.render_to_response(
                self.get_context_data(selected_orcamento_id=orcamento_id, erp_import_rejections=rejected)
            )

        url = reverse('horas:servico_orcamento')
        if orcamento_id:
            url = f'{url}?{urlencode({"orcamento": orcamento_id})}'
        return redirect(url)


class OrcamentoDeleteView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, View):
    def post(self, request, pk):
        queryset = Orcamento.objects.all()
        if not _user_is_admin(request.user):
            queryset = queryset.filter(responsavel=request.user)
        orcamento = get_object_or_404(queryset, pk=pk)
        try:
            orcamento.delete()
            messages.success(request, 'Orçamento removido.')
        except ProtectedError:
            orcamento.ativo = False
            orcamento.save(update_fields=['ativo'])
            messages.warning(
                request,
                'O orçamento possui registros vinculados e foi desativado em vez de removido.',
            )
        return redirect('horas:orcamentos')


class FaseDeleteView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, View):
    def post(self, request, pk):
        fase = get_object_or_404(Fase, pk=pk)
        fase.delete()
        messages.success(request, 'Fase removida.')
        return redirect('horas:fases')


class ServicoDeleteView(GerenteProjetosRequiredMixin, AuthenticatedViewMixin, View):
    def post(self, request, pk):
        servico = get_object_or_404(Servico, pk=pk)
        servico.delete()
        messages.success(request, 'Serviço removido.')
        return redirect('horas:servicos')


@login_required(login_url='login')
def exportar_registros_csv(request):
    if not _user_can_export_csv(request.user):
        raise PermissionDenied

    registros, _, _, _, _ = _filter_registros(request, allow_usuario_filter=True)
    registros_exportados = list(registros.filter(processado=Registro.PROCESSADO_NAO))
    if not registros_exportados:
        messages.warning(request, 'Nenhum registro pendente para exportar.')
        return redirect('horas:registros')

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="apontamento_{date.today().isoformat()}.csv"'
    )
    response.write('\ufeff')
    writer = csv.writer(response, delimiter=';')
    writer.writerow([
        'Consultor',
        'Orcamento',
        'Servico',
        'Data',
        'Hora Inicio',
        'Hora Fim',
        'Descr Atividade',
        'Nr Chamado',
        'Cod. Fase',
    ])
    for registro in registros_exportados:
        writer.writerow(
            [
                getattr(getattr(registro.user, 'profile', None), 'codigoerp', 0),
                registro.orcamento.codigo,
                registro.servico.codigo if registro.servico else '',
                registro.data.strftime('%d/%m/%Y'),
                registro.hora_inicio.strftime('%H:%M'),
                registro.hora_fim.strftime('%H:%M'),
                registro.descricao,
                registro.orcamento.numero_chamado,
                registro.fase.codigo if registro.fase else '',
            ]
        )
    return response


@login_required(login_url='login')
def exportar_estimativa_xlsx(request, pk):
    estimativa = get_object_or_404(_base_estimativas_queryset(request.user), pk=pk)
    try:
        arquivo = _build_estimativa_xlsx(estimativa)
    except (FileNotFoundError, ValueError) as exc:
        messages.error(request, str(exc))
        return redirect('horas:estimativas')

    cliente = _sanitize_filename_part(estimativa.cliente)
    projeto = _sanitize_filename_part(estimativa.projeto)
    filename = f'EHM DEVS - {cliente} - {projeto}.xlsx'
    response = HttpResponse(
        arquivo.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response



def _planejamento_solicitacoes(user):
    from django.db.models import Q
    queryset = Solicitacao.objects.all()
    if _user_is_admin(user):
        return queryset
    return queryset.filter(Q(solicitante=user) | Q(pmo_usuario=user))


class PlanejamentoView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/planejamento.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        items = list(_planejamento_solicitacoes(self.request.user).prefetch_related('subtarefas'))
        for item in items:
            total = sum(task.minutos for task in item.subtarefas.all())
            item.total_planejado = f'{total // 60:02d}:{total % 60:02d}'
        context.update(section='planejamento', solicitacoes=items)
        return context


class SubTarefaView(AuthenticatedViewMixin, SidebarContextMixin, TemplateView):
    template_name = 'horas/subtarefa_form.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            self.solicitacao = get_object_or_404(_planejamento_solicitacoes(request.user), pk=kwargs['solicitacao_pk'])
            self.subtarefa = (get_object_or_404(self.solicitacao.subtarefas, pk=kwargs['pk'])
                              if 'pk' in kwargs else None)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from .forms import SubTarefaForm
        context = super().get_context_data(**kwargs)
        context.update(section='planejamento', solicitacao=self.solicitacao, subtarefa=self.subtarefa,
                       excluir=self.kwargs.get('excluir', False))
        context.setdefault('form', SubTarefaForm(instance=self.subtarefa))
        return context

    def post(self, request, *args, **kwargs):
        from .forms import SubTarefaForm
        if kwargs.get('excluir'):
            self.subtarefa.delete()
            messages.success(request, 'Subtarefa excluída com sucesso.')
        else:
            form = SubTarefaForm(request.POST, instance=self.subtarefa)
            if not form.is_valid():
                return self.render_to_response(self.get_context_data(form=form))
            item = form.save(commit=False)
            item.solicitacao = self.solicitacao
            item.save()
            messages.success(request, 'Subtarefa salva com sucesso.')
        return redirect('horas:planejamento')
