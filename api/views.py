import ipaddress
import json
from django.http import HttpResponse
from django.db.models.functions import TruncDate
from rest_framework import viewsets, status, permissions
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.authtoken.models import Token
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.db.models import Sum, Count, F, Q, Case, When, Value, IntegerField
from django.db import transaction
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal

from .permissions import RoleBasedAccessPermission, IsAdminUserOnly, get_user_role
from .live_speed import get_or_compute_live_json
from .models import (
    ShopSettings,
    Party,
    CustomerSite,
    Category,
    Product,
    Bank,
    Transaction,
    TransactionItem,
    ExpenseCategory,
    Expense,
    Hawlat,
    UserProfile,
    InvoiceEditLog,
    EngineerWithdrawRequest
)
from .serializers import (
    ShopSettingsSerializer,
    PartySerializer,
    CustomerSiteSerializer,
    CategorySerializer,
    ProductSerializer,
    BankSerializer,
    TransactionSerializer,
    InvoiceEditLogSerializer,
    ExpenseCategorySerializer,
    ExpenseSerializer,
    HawlatSerializer,
    UserSerializer,
    UserProfileSerializer
)

class ShopSettingsViewSet(viewsets.ModelViewSet):
    queryset = ShopSettings.objects.all()
    serializer_class = ShopSettingsSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        # Ensure at least one default settings object exists
        if not ShopSettings.objects.exists():
            ShopSettings.objects.create()
        return ShopSettings.objects.all()

class PartyViewSet(viewsets.ModelViewSet):
    queryset = Party.objects.prefetch_related('sites').order_by('-created_at')
    serializer_class = PartySerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        party_type = self.request.query_params.get('party_type')
        search = self.request.query_params.get('search')

        if party_type:
            if party_type == 'customer':
                qs = qs.filter(Q(party_type='customer') | Q(party_type='both'))
            elif party_type == 'supplier':
                qs = qs.filter(Q(party_type='supplier') | Q(party_type='both'))
            elif party_type == 'engineer':
                qs = qs.filter(party_type='engineer')
        
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(phone__icontains=search) |
                Q(business_name__icontains=search)
            )

        return qs

    def list(self, request, *args, **kwargs):
        cache_key = f"parties::{request.GET.urlencode()}"
        is_paginated = request.query_params.get('paginated') == 'true'
        is_light = request.query_params.get('light') == 'true'

        def _build():
            bn_to_en = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')

            def norm_digits(s):
                return str(s or '').translate(bn_to_en)

            def norm_phone(s):
                return ''.join(ch for ch in norm_digits(s).lower() if ch not in ' -+()')

            party_type_param = request.query_params.get('party_type')

            if is_light:
                qs_light = self.filter_queryset(self.get_queryset()).prefetch_related(None)
                rows = list(qs_light.values(
                    'id', 'party_type', 'name', 'business_name', 'customer_type', 'supply_type',
                    'phone', 'alt_phone', 'address', 'opening_balance', 'credit_limit',
                    'credit_days', 'discount_percent', 'total_due', 'advance_balance',
                    'total_purchases', 'total_sales', 'note'
                ))
                for r in rows:
                    r['opening_balance'] = float(r['opening_balance'] or 0)
                    r['credit_limit'] = float(r['credit_limit'] or 0)
                    r['discount_percent'] = float(r['discount_percent'] or 0)
                    r['total_due'] = float(r['total_due'] or 0)
                    r['advance_balance'] = float(r['advance_balance'] or 0)
                    r['total_purchases'] = float(r['total_purchases'] or 0)
                    r['total_sales'] = float(r['total_sales'] or 0)
                    r['sites'] = []
                return json.dumps(rows, ensure_ascii=False).encode('utf-8')

            if not is_paginated:
                resp = super(PartyViewSet, self).list(request, *args, **kwargs)
                return json.dumps(resp.data, ensure_ascii=False, default=lambda o: float(o) if isinstance(o, Decimal) else str(o)).encode('utf-8')

            # Base queryset filtered only by party_type (search is applied below with full Bengali/phone normalization)
            base_qs = Party.objects.order_by('-created_at')
            if party_type_param == 'customer':
                base_qs = base_qs.filter(Q(party_type='customer') | Q(party_type='both'))
            elif party_type_param == 'supplier':
                base_qs = base_qs.filter(Q(party_type='supplier') | Q(party_type='both'))
            elif party_type_param == 'engineer':
                base_qs = base_qs.filter(party_type='engineer')

            all_rows = list(base_qs.values(
                'id', 'party_type', 'name', 'business_name', 'customer_type', 'supply_type',
                'phone', 'alt_phone', 'email', 'country', 'division', 'district', 'thana',
                'address', 'postcode', 'id_type', 'nid', 'tin_number',
                'opening_balance', 'credit_limit', 'credit_days', 'discount_percent',
                'total_due', 'advance_balance', 'total_purchases', 'total_sales',
                'joined_date', 'note', 'photo_url', 'created_at', 'updated_at'
            ))

            # If engineer tab, compute exact live commission due server-side so browser never downloads 2,855 transactions
            if party_type_param == 'engineer' and all_rows:
                eng_txs = list(
                    Transaction.objects.exclude(notes__contains='isHistoricalLedger').values(
                        'party_id', 'transaction_type', 'status', 'paid_amount', 'total_amount', 'notes'
                    )
                )
                parsed_sales = []
                payments_by_party = {}
                for t in eng_txs:
                    tt = t['transaction_type']
                    pid = t['party_id']
                    if pid and tt in ('payment_out', 'payment_in', 'payment', 'expense'):
                        payments_by_party[pid] = payments_by_party.get(pid, 0.0) + float(t['paid_amount'] or t['total_amount'] or 0)
                    if (tt == 'sale' or not tt) and t['status'] not in ('pending', 'draft', 'cancelled', 'rejected'):
                        meta = {}
                        ns = t['notes'] or ''
                        if ns.strip().startswith('{'):
                            try:
                                meta = json.loads(ns.split('\n')[0])
                            except Exception:
                                meta = {}
                        parsed_sales.append((pid, meta))

                for r in all_rows:
                    pid_str = str(r['id'])
                    pname_low = (r['name'] or '').strip().lower()
                    tot_comm = 0.0
                    for s_pid, meta in parsed_sales:
                        m_id = str(meta.get('engineerId') or '') == pid_str
                        m_name = bool(meta.get('engineerName') and pname_low and str(meta.get('engineerName')).strip().lower() == pname_low)
                        m_direct = str(s_pid or '') == pid_str
                        if m_id or m_name or m_direct:
                            comm = float(meta.get('engineerTotalCommission') or 0)
                            if comm <= 0:
                                comm = float(meta.get('engineerRodKg') or 0) * float(meta.get('engineerRodRate') or 0) + float(meta.get('engineerCementBags') or 0) * float(meta.get('engineerCementRate') or 0)
                            tot_comm += comm
                    tot_paid = payments_by_party.get(r['id'], 0.0)
                    r['total_due'] = max(0.0, float(r['opening_balance'] or 0) + tot_comm - tot_paid)
                    r['advance_balance'] = 0.0

            total_count = len(all_rows)
            overall_due = sum(float(r['total_due'] or 0) for r in all_rows)
            overall_advance = sum(float(r['advance_balance'] or 0) for r in all_rows)

            q_raw = (request.query_params.get('q') or request.query_params.get('search') or '').strip()
            q_low = q_raw.lower()
            q_norm = norm_phone(q_raw)
            filter_type = (request.query_params.get('filter_type') or 'সব').strip()
            filter_due = (request.query_params.get('filter_due') or 'সব').strip()
            start_date = (request.query_params.get('start_date') or '').strip()
            end_date = (request.query_params.get('end_date') or '').strip()
            min_due_str = norm_digits(request.query_params.get('min_due') or '').strip()
            max_due_str = norm_digits(request.query_params.get('max_due') or '').strip()
            division_param = (request.query_params.get('division') or 'সব').strip()

            min_due_val = float(min_due_str) if min_due_str else None
            max_due_val = float(max_due_str) if max_due_str else None
            default_ctype = 'খুচরা গ্রাহক' if party_type_param == 'customer' else 'রড'

            filtered_rows = []
            for r in all_rows:
                if q_raw:
                    p_name = (r['name'] or '').lower()
                    p_biz = (r['business_name'] or '').lower()
                    p_addr = (r['address'] or '').lower()
                    p_email = (r['email'] or '').lower()
                    p_phone = r['phone'] or ''
                    p_alt = r['alt_phone'] or ''
                    matched = (
                        q_low in p_name
                        or q_low in p_biz
                        or q_low in p_addr
                        or (q_norm and (q_norm in norm_phone(p_phone) or q_norm in norm_phone(p_alt)))
                        or q_raw in p_phone
                        or q_low in p_email
                    )
                    if not matched:
                        continue

                if filter_type and filter_type != 'সব':
                    c_type = r['customer_type'] or default_ctype
                    if c_type != filter_type:
                        continue

                due_v = float(r['total_due'] or 0)
                if filter_due == 'বকেয়া আছে' and due_v <= 0:
                    continue
                elif filter_due not in ('সব', 'বকেয়া আছে', '') and due_v > 0:
                    continue

                jd_str = r['joined_date'].isoformat() if r['joined_date'] else ''
                if start_date and jd_str < start_date:
                    continue
                if end_date and jd_str > end_date:
                    continue

                if min_due_val is not None and due_v < min_due_val:
                    continue
                if max_due_val is not None and due_v > max_due_val:
                    continue

                if division_param and division_param != 'সব' and (r['division'] or 'ঢাকা') != division_param:
                    continue

                filtered_rows.append(r)

            filtered_count = len(filtered_rows)
            try:
                page = max(1, int(request.query_params.get('page') or 1))
            except Exception:
                page = 1
            try:
                page_size = max(1, min(500, int(request.query_params.get('page_size') or 10)))
            except Exception:
                page_size = 10

            total_pages = max(1, (filtered_count + page_size - 1) // page_size)
            if page > total_pages:
                page = total_pages
            start_idx = (page - 1) * page_size
            page_rows = filtered_rows[start_idx : start_idx + page_size]

            page_ids = [r['id'] for r in page_rows]
            sites_by_party = {}
            if page_ids:
                local_tz = timezone.get_current_timezone()
                for s in CustomerSite.objects.filter(customer_id__in=page_ids).order_by('-created_at').values(
                    'id', 'customer_id', 'customer__name', 'name', 'address', 'contact_person', 'contact_phone', 'created_at', 'updated_at'
                ):
                    ca = s['created_at']
                    ua = s['updated_at']
                    sites_by_party.setdefault(s['customer_id'], []).append({
                        'id': s['id'],
                        'customer_name': s['customer__name'],
                        'name': s['name'],
                        'address': s['address'],
                        'contact_person': s['contact_person'],
                        'contact_phone': s['contact_phone'],
                        'created_at': ca.astimezone(local_tz).isoformat() if (ca and timezone.is_aware(ca)) else (ca.isoformat() if ca else None),
                        'updated_at': ua.astimezone(local_tz).isoformat() if (ua and timezone.is_aware(ua)) else (ua.isoformat() if ua else None),
                        'customer': s['customer_id'],
                    })

            local_tz = timezone.get_current_timezone()
            results = []
            for r in page_rows:
                ca = r['created_at']
                ua = r['updated_at']
                jd = r['joined_date']
                results.append({
                    'id': r['id'],
                    'sites': sites_by_party.get(r['id'], []),
                    'party_type': r['party_type'],
                    'name': r['name'],
                    'business_name': r['business_name'],
                    'customer_type': r['customer_type'],
                    'supply_type': r['supply_type'],
                    'phone': r['phone'],
                    'alt_phone': r['alt_phone'],
                    'email': r['email'],
                    'country': r['country'],
                    'division': r['division'],
                    'district': r['district'],
                    'thana': r['thana'],
                    'address': r['address'],
                    'postcode': r['postcode'],
                    'id_type': r['id_type'],
                    'nid': r['nid'],
                    'tin_number': r['tin_number'],
                    'opening_balance': float(r['opening_balance'] or 0),
                    'credit_limit': float(r['credit_limit'] or 0),
                    'credit_days': r['credit_days'],
                    'discount_percent': float(r['discount_percent'] or 0),
                    'total_due': float(r['total_due'] or 0),
                    'advance_balance': float(r['advance_balance'] or 0),
                    'total_purchases': float(r['total_purchases'] or 0),
                    'total_sales': float(r['total_sales'] or 0),
                    'joined_date': jd.isoformat() if jd else None,
                    'note': r['note'],
                    'photo_url': r['photo_url'],
                    'created_at': ca.astimezone(local_tz).isoformat() if (ca and timezone.is_aware(ca)) else (ca.isoformat() if ca else None),
                    'updated_at': ua.astimezone(local_tz).isoformat() if (ua and timezone.is_aware(ua)) else (ua.isoformat() if ua else None),
                })

            payload = {
                'results': results,
                'page': page,
                'pageSize': page_size,
                'totalPages': total_pages,
                'filteredCount': filtered_count,
                'totalCount': total_count,
                'totalDue': round(overall_due, 2),
                'totalAdvance': round(overall_advance, 2),
            }
            return json.dumps(payload, ensure_ascii=False).encode('utf-8')

        return HttpResponse(get_or_compute_live_json(cache_key, _build), content_type='application/json')

    def perform_create(self, serializer):
        from .serializers import recalculate_party_balances
        instance = serializer.save()
        recalculate_party_balances(instance)

    def perform_update(self, serializer):
        from .serializers import recalculate_party_balances
        instance = serializer.save()
        recalculate_party_balances(instance)

    @action(detail=True, methods=['post'], url_path='set-portal-password')
    def set_portal_password(self, request, pk=None):
        party = self.get_object()
        if party.party_type != 'engineer':
            return Response(
                {'detail': 'বর্তমানে শুধুমাত্র ইঞ্জিনিয়ার পোর্টাল চালু রয়েছে।'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = (request.data.get('email') or party.email or '').strip().lower()
        password = (request.data.get('password') or '').strip()

        if not email or '@' not in email:
            return Response(
                {'detail': 'পোর্টাল লগইনের জন্য একটি সঠিক ইমেইল ঠিকানা দিন।'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(password) < 6:
            return Response(
                {'detail': 'পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে।'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_user = User.objects.filter(email__iexact=email).first()
        if existing_user:
            existing_role = get_user_role(existing_user)
            if existing_role not in ('customer', 'engineer'):
                return Response(
                    {'detail': 'এই ইমেইলটি ইতিমধ্যে একটি ERP অ্যাডমিন/স্টাফ অ্যাকাউন্ট হিসেবে ব্যবহৃত হচ্ছে।'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            existing_user.set_password(password)
            existing_user.is_active = True
            existing_user.save(update_fields=['password', 'is_active'])
            profile, _ = UserProfile.objects.get_or_create(user=existing_user)
            profile.role = 'engineer'
            profile.is_active = True
            if not profile.full_name:
                profile.full_name = party.name
            if not profile.phone and party.phone:
                profile.phone = party.phone
            profile.save(update_fields=['role', 'is_active', 'full_name', 'phone'])
        else:
            base_username = email[:140]
            username = base_username
            suffix = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f'{base_username[:130]}_{suffix}'
                suffix += 1
            new_user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=(party.name or '')[:30],
            )
            profile, _ = UserProfile.objects.get_or_create(user=new_user)
            profile.role = 'engineer'
            profile.full_name = party.name
            profile.phone = party.phone
            profile.is_active = True
            profile.save()

        if (party.email or '').strip().lower() != email:
            party.email = email
            party.save(update_fields=['email'])

        return Response(
            {
                'detail': 'ইঞ্জিনিয়ার পোর্টালের পাসওয়ার্ড সফলভাবে সেট করা হয়েছে।',
                'email': email,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='resend-portal-credentials')
    def resend_portal_credentials(self, request, pk=None):
        party = self.get_object()
        if party.party_type != 'engineer':
            return Response(
                {'detail': 'বর্তমানে শুধুমাত্র ইঞ্জিনিয়ার পোর্টাল চালু রয়েছে।'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not party.email:
            return Response(
                {'detail': 'এই প্রোফাইলে কোনো জিমেইল/ইমেইল যুক্ত নেই।'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        result = _provision_party_portal_account(party, force_reset=True)
        if not result.get('ok'):
            return Response(
                {'detail': result.get('message', 'পোর্টাল তথ্য পাঠানো যায়নি।')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({'detail': result['message'], 'email': party.email}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        parties_data = request.data.get('parties', [])
        if not isinstance(parties_data, list):
            return Response({'error': 'parties must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        updated_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(parties_data):
                phone = str(item.get('phone', '')).strip()
                name = str(item.get('name', '')).strip()
                business_name = str(item.get('business_name', '')).strip()
                address = str(item.get('address', '')).strip()
                if not name:
                    errors.append(f"রো #{idx + 1}: কাস্টমার/সাপ্লায়ারের নাম প্রদান করা আবশ্যক।")
                    continue
                if not phone:
                    phone = f"01000{idx+1:06d}"
                    party = Party.objects.filter(name=name, address=address).first() if address else None
                else:
                    party = Party.objects.filter(phone=phone).first()

                party_type = item.get('party_type', 'customer')
                if party_type not in ['customer', 'supplier', 'engineer', 'both']:
                    party_type = 'customer'


                try:
                    opening_balance = Decimal(str(item.get('opening_balance', 0) or 0))
                except Exception:
                    opening_balance = Decimal('0.00')

                try:
                    total_due = Decimal(str(item.get('total_due', opening_balance) or opening_balance))
                except Exception:
                    total_due = opening_balance

                from .serializers import recalculate_party_balances
                if party:
                    party.name = name
                    if business_name:
                        party.business_name = business_name
                    if address:
                        party.address = address
                    if 'opening_balance' in item:
                        party.opening_balance = opening_balance
                    if 'total_due' in item or 'opening_balance' in item:
                        party.total_due = total_due
                    party.save()
                    recalculate_party_balances(party)
                    updated_count += 1
                else:
                    new_p = Party.objects.create(
                        name=name,
                        phone=phone,
                        party_type=party_type,
                        business_name=business_name,
                        address=address,
                        opening_balance=opening_balance,
                        total_due=total_due
                    )
                    recalculate_party_balances(new_p)
                    created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import-ledger')
    def bulk_import_ledger(self, request):
        """
        Bulk imports historical customer ledger entries from Excel / CSV.
        Guarantees ZERO adverse effects on live inventory stock, cash balances, or bank accounts.
        Just creates ledger transactions and items, and updates the customer's total_sales and total_due.
        """
        import json
        from datetime import datetime, date

        def parse_date(val):
            if not val:
                return timezone.now()
            if isinstance(val, (datetime, timezone.datetime)):
                return timezone.make_aware(val) if timezone.is_naive(val) else val
            if isinstance(val, date):
                return timezone.make_aware(datetime.combine(val, datetime.min.time()))
            try:
                fval = float(val)
                if 20000 < fval < 70000:
                    dt = datetime(1899, 12, 30) + timedelta(days=fval)
                    return timezone.make_aware(dt)
            except (ValueError, TypeError):
                pass
            val_str = str(val).strip()
            bn_to_en = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')
            val_str = val_str.translate(bn_to_en)
            for fmt in ['%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d', '%d.%m.%Y', '%Y-%m-%d %H:%M:%S', '%d-%m-%Y %H:%M:%S']:
                try:
                    raw_p = val_str.split('T')[0] if ('T' in val_str and fmt in ['%Y-%m-%d', '%d-%m-%Y']) else val_str
                    dt = datetime.strptime(raw_p, fmt)
                    return timezone.make_aware(dt)
                except Exception:
                    continue
            return timezone.now()

        entries_data = request.data.get('entries', [])
        default_party_id = request.data.get('party_id')
        clear_existing = request.data.get('clear_existing', False)
        group_by_date = request.data.get('group_by_date', True)  # Default True: combine same date items into one invoice

        if not isinstance(entries_data, list):
            return Response({'error': 'entries must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        default_party = None
        if default_party_id:
            default_party = Party.objects.filter(id=default_party_id).first()

        created_transactions_count = 0
        affected_parties = set()
        errors = []

        with transaction.atomic():
            if clear_existing and default_party:
                Transaction.objects.filter(
                    Q(party=default_party) | Q(party_name__iexact=default_party.name),
                    Q(notes__icontains='isHistoricalLedger') | Q(invoice_no__icontains=f"-LEG-{default_party.id}-") | Q(invoice_no__icontains='-LEG-')
                ).delete()

            if group_by_date:
                # Group sales entries by (party_key, date_key) so they become 1 invoice with multiple items
                # And process payments individually or grouped
                grouped_orders = {}
                direct_receipts = []

                for idx, item in enumerate(entries_data):
                    # 1. Resolve Party
                    party = None
                    p_id = item.get('party_id')
                    if p_id:
                        party = Party.objects.filter(id=p_id).first()
                    if not party and default_party:
                        party = default_party

                    p_phone = str(item.get('phone', '') or item.get('customer_phone', '')).strip()
                    p_name = str(item.get('name', '') or item.get('customer_name', '') or item.get('party_name', '')).strip()

                    if not party and p_phone:
                        party = Party.objects.filter(phone=p_phone).first()
                    if not party and p_name:
                        clean_p_name = p_name.strip()
                        party = Party.objects.filter(name__iexact=clean_p_name).first()
                        if not party:
                            party = Party.objects.filter(name__icontains=clean_p_name).first()

                    if not party:
                        if p_name:
                            party = Party.objects.create(
                                name=p_name,
                                phone=p_phone or f"01000{Party.objects.count() + 1:06d}",
                                party_type='customer',
                                address=str(item.get('address', '')),
                                opening_balance=Decimal('0.00'),
                                total_due=Decimal('0.00'),
                                total_sales=Decimal('0.00')
                            )
                        else:
                            errors.append(f"রো #{idx + 1}: কাস্টমার চিহ্নিত করা যায়নি।")
                            continue

                    affected_parties.add(party)

                    # Parse values
                    entry_date = parse_date(item.get('date') or item.get('created_at'))
                    d_str = entry_date.strftime('%Y%m%d')
                    desc = str(item.get('description') or item.get('particulars') or item.get('product_name') or '').strip()
                    note_text = str(item.get('note') or item.get('notes') or item.get('remarks') or '').strip()
                    inv_no = str(item.get('invoice_no') or item.get('voucher_no') or item.get('ref_no') or '').strip()

                    method = str(item.get('payment_method') or 'cash').strip().lower()
                    if 'bank' in method or 'ব্যাংক' in method:
                        method = 'bank'
                    elif 'cheque' in method or 'চেক' in method:
                        method = 'cheque'
                    elif 'bkash' in method or 'nagad' in method or 'মোবাইল' in method:
                        method = 'mobile_banking'
                    else:
                        method = 'cash'

                    try:
                        debit = Decimal(str(item.get('debit', 0) or item.get('bill_amount', 0) or item.get('sale_amount', 0) or 0))
                    except Exception:
                        debit = Decimal('0.00')

                    try:
                        credit = Decimal(str(item.get('credit', 0) or item.get('paid_amount', 0) or item.get('deposit_amount', 0) or 0))
                    except Exception:
                        credit = Decimal('0.00')

                    try:
                        qty = Decimal(str(item.get('quantity', 1) or 1))
                    except Exception:
                        qty = Decimal('1.00')

                    try:
                        rate = Decimal(str(item.get('rate', 0) or item.get('price', 0) or 0))
                    except Exception:
                        rate = Decimal('0.00')

                    unit = str(item.get('unit') or 'টি').strip()

                    # Opening Balance Check
                    is_opening = (
                        'opening' in desc.lower() or
                        'প্রারম্ভিক' in desc or
                        'পূর্বের জের' in desc or
                        'পূর্বের বকেয়া' in desc or
                        'পূর্বের বকেয়া' in desc or
                        item.get('type') == 'opening'
                    )
                    if is_opening:
                        op_amt = debit if debit > 0 else (credit if credit > 0 else Decimal('0.00'))
                        if op_amt > 0:
                            party.opening_balance = op_amt
                            party.save(update_fields=['opening_balance'])
                        continue

                    # If this row is a sale item (debit > 0)
                    if debit > 0:
                        group_key = f"{party.id}_{d_str}_{inv_no}"
                        if group_key not in grouped_orders:
                            grouped_orders[group_key] = {
                                'party': party,
                                'date': entry_date,
                                'd_str': d_str,
                                'inv_no': inv_no,
                                'method': method,
                                'total_debit': Decimal('0.00'),
                                'total_credit': Decimal('0.00'),
                                'items': [],
                                'notes': []
                            }
                        grouped_orders[group_key]['total_debit'] += debit
                        grouped_orders[group_key]['total_credit'] += credit
                        grouped_orders[group_key]['items'].append({
                            'desc': desc or 'পণ্য বিক্রয়',
                            'qty': qty if qty > 0 else Decimal('1.00'),
                            'rate': rate if rate > 0 else debit,
                            'unit': unit,
                            'total': debit
                        })
                        if note_text:
                            grouped_orders[group_key]['notes'].append(note_text)

                    # If this row is a payment in (credit > 0 without debit)
                    elif credit > 0:
                        direct_receipts.append({
                            'party': party,
                            'date': entry_date,
                            'd_str': d_str,
                            'inv_no': inv_no,
                            'method': method,
                            'amount': credit,
                            'desc': desc or 'নগদ জমা',
                            'note': note_text
                        })

                # Create Grouped Sale Invoices (1 invoice per date)
                for g_idx, (g_key, g_data) in enumerate(grouped_orders.items()):
                    party = g_data['party']
                    total_amount = g_data['total_debit']
                    paid_amount = g_data['total_credit']
                    due_amount = max(Decimal('0.00'), total_amount - paid_amount)
                    base_inv = g_data['inv_no'] or f"INV-LEG-{party.id}-{g_data['d_str']}"
                    unique_inv = base_inv
                    c = 1
                    while Transaction.objects.filter(invoice_no=unique_inv).exists():
                        unique_inv = f"{base_inv}-{c}"
                        c += 1

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': " | ".join(g_data['notes']) if g_data['notes'] else 'পূর্বের খতিয়ান চালান'
                    }

                    tx = Transaction.objects.create(
                        party=party,
                        party_name=party.name,
                        party_phone=party.phone,
                        transaction_type='sale',
                        status='completed',
                        subtotal=total_amount,
                        total_amount=total_amount,
                        paid_amount=paid_amount,
                        due_amount=due_amount,
                        payment_method=g_data['method'],
                        invoice_no=unique_inv,
                        created_at=g_data['date'],
                        notes=json.dumps(notes_meta)
                    )
                    created_transactions_count += 1

                    # Add all item lines to this single invoice
                    for itm in g_data['items']:
                        TransactionItem.objects.create(
                            transaction=tx,
                            product=None,
                            product_name=itm['desc'],
                            quantity=itm['qty'],
                            price=itm['rate'],
                            unit=itm['unit'],
                            total=itm['total']
                        )

                # Create Receipt Transactions
                for r_idx, r_data in enumerate(direct_receipts):
                    party = r_data['party']
                    base_inv = r_data['inv_no'] or f"RCV-LEG-{party.id}-{r_data['d_str']}-{r_idx+1:03d}"
                    unique_inv = base_inv
                    c = 1
                    while Transaction.objects.filter(invoice_no=unique_inv).exists():
                        unique_inv = f"{base_inv}-{c}"
                        c += 1

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': r_data['note'] or r_data['desc'] or 'টাকা জমা'
                    }

                    Transaction.objects.create(
                        party=party,
                        party_name=party.name,
                        party_phone=party.phone,
                        transaction_type='payment_in',
                        status='completed',
                        subtotal=Decimal('0.00'),
                        total_amount=r_data['amount'],
                        paid_amount=r_data['amount'],
                        due_amount=Decimal('0.00'),
                        payment_method=r_data['method'],
                        invoice_no=unique_inv,
                        created_at=r_data['date'],
                        notes=json.dumps(notes_meta)
                    )
                    created_transactions_count += 1

            else:
                # Row by row mode (independent line entries)
                for idx, item in enumerate(entries_data):
                    # 1. Resolve Party
                    party = None
                    p_id = item.get('party_id')
                    if p_id:
                        party = Party.objects.filter(id=p_id).first()
                    if not party and default_party:
                        party = default_party

                    p_phone = str(item.get('phone', '') or item.get('customer_phone', '')).strip()
                    p_name = str(item.get('name', '') or item.get('customer_name', '') or item.get('party_name', '')).strip()

                    if not party and p_phone:
                        party = Party.objects.filter(phone=p_phone).first()
                    if not party and p_name:
                        clean_p_name = p_name.strip()
                        party = Party.objects.filter(name__iexact=clean_p_name).first()
                        if not party:
                            party = Party.objects.filter(name__icontains=clean_p_name).first()

                    if not party:
                        if p_name:
                            party = Party.objects.create(
                                name=p_name,
                                phone=p_phone or f"01000{Party.objects.count() + 1:06d}",
                                party_type='customer',
                                address=str(item.get('address', '')),
                                opening_balance=Decimal('0.00'),
                                total_due=Decimal('0.00'),
                                total_sales=Decimal('0.00')
                            )
                        else:
                            errors.append(f"রো #{idx + 1}: কাস্টমার চিহ্নিত করা যায়নি।")
                            continue

                    affected_parties.add(party)

                    # 2. Parse Date & Details
                    entry_date = parse_date(item.get('date') or item.get('created_at'))
                    d_str = entry_date.strftime('%Y%m%d')

                    desc = str(item.get('description') or item.get('particulars') or item.get('product_name') or '').strip()
                    note_text = str(item.get('note') or item.get('notes') or item.get('remarks') or '').strip()
                    inv_no = str(item.get('invoice_no') or item.get('voucher_no') or item.get('ref_no') or '').strip()
                    method = str(item.get('payment_method') or 'cash').strip().lower()
                    if 'bank' in method or 'ব্যাংক' in method:
                        method = 'bank'
                    elif 'cheque' in method or 'চেক' in method:
                        method = 'cheque'
                    elif 'bkash' in method or 'nagad' in method or 'মোবাইল' in method:
                        method = 'mobile_banking'
                    else:
                        method = 'cash'

                    try:
                        debit = Decimal(str(item.get('debit', 0) or item.get('bill_amount', 0) or item.get('sale_amount', 0) or 0))
                    except Exception:
                        debit = Decimal('0.00')

                    try:
                        credit = Decimal(str(item.get('credit', 0) or item.get('paid_amount', 0) or item.get('deposit_amount', 0) or 0))
                    except Exception:
                        credit = Decimal('0.00')

                    try:
                        qty = Decimal(str(item.get('quantity', 1) or 1))
                    except Exception:
                        qty = Decimal('1.00')

                    try:
                        rate = Decimal(str(item.get('rate', 0) or item.get('price', 0) or 0))
                    except Exception:
                        rate = Decimal('0.00')

                    unit = str(item.get('unit') or 'টি').strip()

                    # Check if Opening Balance
                    is_opening = (
                        'opening' in desc.lower() or
                        'প্রারম্ভিক' in desc or
                        'পূর্বের জের' in desc or
                        'পূর্বের বকেয়া' in desc or
                        'পূর্বের বকেয়া' in desc or
                        item.get('type') == 'opening'
                    )

                    if is_opening:
                        op_amt = debit if debit > 0 else (credit if credit > 0 else Decimal('0.00'))
                        if op_amt > 0:
                            party.opening_balance = op_amt
                            party.save(update_fields=['opening_balance'])
                        continue

                    notes_meta = {
                        'isHistoricalLedger': True,
                        'userNote': note_text or desc or 'পূর্বের খতিয়ান এন্ট্রি'
                    }

                    # Sale / Bill entry
                    if debit > 0:
                        base_inv = inv_no or f"INV-LEG-{party.id}-{d_str}-{idx+1:03d}"
                        unique_inv = base_inv
                        c = 1
                        while Transaction.objects.filter(invoice_no=unique_inv).exists():
                            unique_inv = f"{base_inv}-{c}"
                            c += 1

                        due = max(Decimal('0.00'), debit - credit)
                        tx = Transaction.objects.create(
                            party=party,
                            party_name=party.name,
                            party_phone=party.phone,
                            transaction_type='sale',
                            status='completed',
                            subtotal=debit,
                            total_amount=debit,
                            paid_amount=credit,
                            due_amount=due,
                            payment_method=method,
                            invoice_no=unique_inv,
                            created_at=entry_date,
                            notes=json.dumps(notes_meta)
                        )
                        created_transactions_count += 1

                        TransactionItem.objects.create(
                            transaction=tx,
                            product=None,
                            product_name=desc or 'পণ্য বিক্রয়',
                            quantity=qty if qty > 0 else Decimal('1.00'),
                            price=rate if rate > 0 else debit,
                            unit=unit,
                            total=debit
                        )

                    elif credit > 0:
                        base_inv = inv_no or f"RCV-LEG-{party.id}-{d_str}-{idx+1:03d}"
                        unique_inv = base_inv
                        c = 1
                        while Transaction.objects.filter(invoice_no=unique_inv).exists():
                            unique_inv = f"{base_inv}-{c}"
                            c += 1

                        Transaction.objects.create(
                            party=party,
                            party_name=party.name,
                            party_phone=party.phone,
                            transaction_type='payment_in',
                            status='completed',
                            subtotal=Decimal('0.00'),
                            total_amount=credit,
                            paid_amount=credit,
                            due_amount=Decimal('0.00'),
                            payment_method=method,
                            invoice_no=unique_inv,
                            created_at=entry_date,
                            notes=json.dumps(notes_meta)
                        )
                        created_transactions_count += 1

            # 3. Synchronize party total_sales, total_due, and advance_balance
            from .serializers import recalculate_party_balances
            for party in affected_parties:
                recalculate_party_balances(party)

        return Response({
            'success': True,
            'created_count': created_transactions_count,
            'affected_parties_count': len(affected_parties),
            'errors': errors
        }, status=status.HTTP_200_OK)

class CustomerSiteViewSet(viewsets.ModelViewSet):
    queryset = CustomerSite.objects.all().order_by('-created_at')
    serializer_class = CustomerSiteSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = self.request.query_params.get('customer') or self.request.query_params.get('customer_id') or self.request.query_params.get('party')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(address__icontains=search) |
                Q(contact_person__icontains=search) |
                Q(contact_phone__icontains=search)
            )
        return qs

class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all().order_by('name')
    serializer_class = CategorySerializer
    permission_classes = [RoleBasedAccessPermission]

from rest_framework.decorators import action
from .services import recalculate_product_stock_and_cost, generate_product_cost_log

def apply_product_custom_ordering(qs):
    cat_order = Case(
        When(Q(category_name='রড') | Q(category__name='রড') | Q(name__icontains='রড') | Q(brand__iexact='BSRM') | Q(brand__iexact='SCRM') | Q(brand__iexact='SCRM TMX') | Q(brand__iexact='KSML') | Q(brand__iexact='HKG') | Q(brand__iexact='DSRM') | Q(brand__iexact='RRM'), then=Value(1)),
        When(Q(category_name='রিং') | Q(category__name='রিং') | Q(name__icontains='রিং') | Q(name__icontains='ring'), then=Value(2)),
        When(Q(category_name='সিমেন্ট') | Q(category__name='সিমেন্ট') | Q(name__icontains='সিমেন্ট') | Q(name__icontains='cement') | Q(brand__icontains='Holcim') | Q(brand__icontains='King') | Q(brand__icontains='Aman'), then=Value(3)),
        default=Value(4),
        output_field=IntegerField()
    )

    sub_order = Case(
        # Rods: BSRM (1), SCRM (2), SCRM TMX (3), KSML (4), HKG (5), DSRM (6), RRM (7)
        When(Q(brand__iexact='BSRM') | Q(name__icontains='BSRM'), then=Value(10)),
        When(Q(brand__iexact='SCRM TMX') | Q(name__icontains='SCRM TMX') | Q(name__icontains='TMX'), then=Value(30)),
        When(Q(brand__iexact='SCRM') | Q(name__icontains='SCRM'), then=Value(20)),
        When(Q(brand__iexact='KSML') | Q(name__icontains='KSML'), then=Value(40)),
        When(Q(brand__iexact='HKG') | Q(name__icontains='HKG'), then=Value(50)),
        When(Q(brand__iexact='DSRM') | Q(name__icontains='DSRM'), then=Value(60)),
        When(Q(brand__iexact='RRM') | Q(name__icontains='RRM'), then=Value(70)),

        # Rings: 3-3, 3-4, 3-7, 7-7, 7-9, Pistol
        When(Q(name__icontains='3-3') | Q(name__icontains='3*3') | Q(name__icontains='3x3') | Q(name__icontains='৩-৩'), then=Value(100)),
        When(Q(name__icontains='3-4') | Q(name__icontains='3*4') | Q(name__icontains='3x4') | Q(name__icontains='৩-৪'), then=Value(110)),
        When(Q(name__icontains='3-7') | Q(name__icontains='3*7') | Q(name__icontains='3x7') | Q(name__icontains='৩-৭'), then=Value(120)),
        When(Q(name__icontains='7-7') | Q(name__icontains='7*7') | Q(name__icontains='7x7') | Q(name__icontains='৭-৭'), then=Value(130)),
        When(Q(name__icontains='7-9') | Q(name__icontains='7*9') | Q(name__icontains='7x9') | Q(name__icontains='৭-৯'), then=Value(140)),
        When(Q(name__icontains='pistol') | Q(name__icontains='পিস্তল'), then=Value(150)),

        # Cements: Strong Structure, Supercrete, Supercrete Plus, Coastal Guard, Waterprotect, King Brand, Aman
        When(Q(name__icontains='Strong Structure') | Q(name__icontains='স্ট্রং স্ট্রাকচার'), then=Value(200)),
        When(Q(name__icontains='Supercrete Plus') | Q(name__icontains='সুপারক্রিট প্লাস'), then=Value(220)),
        When(Q(name__icontains='Supercrete') | Q(name__icontains='সুপারক্রিট'), then=Value(210)),
        When(Q(name__icontains='Coastal Guard') | Q(name__icontains='কোস্টাল গার্ড'), then=Value(230)),
        When(Q(name__icontains='Waterprotect') | Q(name__icontains='ওয়াটারপ্রটেক্ট'), then=Value(240)),
        When(Q(brand__icontains='King Brand') | Q(name__icontains='King Brand') | Q(name__icontains='কিং ব্র্যান্ড'), then=Value(250)),
        When(Q(brand__icontains='Aman') | Q(name__icontains='Aman') | Q(name__icontains='আমান'), then=Value(260)),

        default=Value(999),
        output_field=IntegerField()
    )

    size_order = Case(
        When(Q(name__icontains='৮ মিলি') | Q(name__icontains='8mm') | Q(name__icontains='8 মিলি') | Q(name__icontains='8 মি.লি') | Q(name__icontains='8মি.লি'), then=Value(8)),
        When(Q(name__icontains='১০ মিলি') | Q(name__icontains='10mm') | Q(name__icontains='10 মিলি') | Q(name__icontains='10 মি.লি') | Q(name__icontains='10মি.লি'), then=Value(10)),
        When(Q(name__icontains='১২ মিলি') | Q(name__icontains='12mm') | Q(name__icontains='12 মিলি') | Q(name__icontains='12 মি.লি') | Q(name__icontains='12মি.লি'), then=Value(12)),
        When(Q(name__icontains='১৬ মিলি') | Q(name__icontains='16mm') | Q(name__icontains='16 মিলি') | Q(name__icontains='16 মি.লি') | Q(name__icontains='16মি.লি'), then=Value(16)),
        When(Q(name__icontains='২০ মিলি') | Q(name__icontains='20mm') | Q(name__icontains='20 মিলি') | Q(name__icontains='20 মি.লি') | Q(name__icontains='20মি.লি'), then=Value(20)),
        When(Q(name__icontains='২৫ মিলি') | Q(name__icontains='25mm') | Q(name__icontains='25 মিলি') | Q(name__icontains='25 মি.লি') | Q(name__icontains='25মি.লি'), then=Value(25)),
        default=Value(999),
        output_field=IntegerField()
    )

    return qs.annotate(
        cat_order=cat_order,
        sub_order=sub_order,
        size_order=size_order
    ).order_by('cat_order', 'sub_order', 'size_order', 'name')

class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.select_related('category').all()
    serializer_class = ProductSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        low_stock = self.request.query_params.get('low_stock')
        category_id = self.request.query_params.get('category')
        search = self.request.query_params.get('search')

        if low_stock == 'true':
            qs = qs.filter(stock__lte=F('min_stock'))

        if category_id:
            qs = qs.filter(category_id=category_id)

        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(sku__icontains=search) |
                Q(brand__icontains=search)
            )

        return apply_product_custom_ordering(qs)

    def list(self, request, *args, **kwargs):
        cache_key = f"products::{request.GET.urlencode()}"

        def _build():
            resp = super(ProductViewSet, self).list(request, *args, **kwargs)
            return json.dumps(resp.data, ensure_ascii=False, default=lambda o: float(o) if isinstance(o, Decimal) else str(o)).encode('utf-8')

        return HttpResponse(get_or_compute_live_json(cache_key, _build), content_type='application/json')

    @action(detail=False, methods=['get'], url_path='cost_logs')
    def cost_logs(self, request):
        product_id = request.query_params.get('product_id')
        if product_id:
            data = generate_product_cost_log(product_id)
            return Response(data if data else {'error': 'পণ্য খুঁজে পাওয়া যায়নি'}, status=status.HTTP_200_OK if data else status.HTTP_404_NOT_FOUND)
        
        # If no product_id specified, return logs for all products with transactions
        all_logs = []
        for p in Product.objects.all().order_by('name'):
            p_log = generate_product_cost_log(p)
            if p_log and p_log['logs']:
                all_logs.append(p_log)
        return Response(all_logs, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        products_data = request.data.get('products', [])
        if not isinstance(products_data, list):
            return Response({'error': 'products must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        updated_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(products_data):
                name = str(item.get('name', '')).strip()
                if not name:
                    errors.append(f"রো #{idx + 1}: পণ্যের নাম প্রদান করা আবশ্যক।")
                    continue

                category_name = str(item.get('category_name', '') or item.get('category', '') or '').strip()
                category = None
                if category_name:
                    category, _ = Category.objects.get_or_create(name=category_name)

                try:
                    stock = Decimal(str(item.get('stock', 0) or 0))
                except Exception:
                    stock = Decimal('0.00')

                try:
                    min_stock = Decimal(str(item.get('min_stock', 5) or 5))
                except Exception:
                    min_stock = Decimal('5.00')

                try:
                    purchase_price = Decimal(str(item.get('purchase_price', 0) or 0))
                except Exception:
                    purchase_price = Decimal('0.00')

                try:
                    sell_price = Decimal(str(item.get('sell_price', 0) or 0))
                except Exception:
                    sell_price = Decimal('0.00')

                unit = str(item.get('unit', 'পিস') or 'পিস').strip()
                sku = str(item.get('sku', '') or '').strip() or None
                brand = str(item.get('brand', '') or '').strip()

                product = None
                if sku:
                    product = Product.objects.filter(sku=sku).first()
                if not product:
                    product = Product.objects.filter(name__iexact=name).first()

                if product:
                    product.stock = stock
                    product.purchase_price = purchase_price
                    product.sell_price = sell_price
                    if category:
                        product.category = category
                        product.category_name = category.name
                    if unit:
                        product.unit = unit
                    if brand:
                        product.brand = brand
                    product.save()
                    updated_count += 1
                else:
                    Product.objects.create(
                        name=name,
                        sku=sku,
                        category=category,
                        category_name=category.name if category else '',
                        stock=stock,
                        min_stock=min_stock,
                        unit=unit,
                        purchase_price=purchase_price,
                        sell_price=sell_price,
                        brand=brand
                    )
                    created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'updated_count': updated_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

class BankViewSet(viewsets.ModelViewSet):
    queryset = Bank.objects.all().order_by('name')
    serializer_class = BankSerializer
    permission_classes = [RoleBasedAccessPermission]

    @action(detail=True, methods=['get'], url_path='history')
    def history(self, request, pk=None):
        """Return chronological IN/OUT transaction & expense history for a specific bank account."""
        bank = self.get_object()
        bank_id_str = str(bank.id)
        bank_name_l = (bank.name or '').strip().lower()
        bank_alt_l = (bank.bank_name or '').strip().lower()
        bank_acc_l = (bank.account_number or '').strip().lower()

        def _name_matches(raw_val):
            if not raw_val:
                return False
            s = str(raw_val).strip().lower()
            if not s:
                return False
            if bank_acc_l and len(bank_acc_l) >= 4 and bank_acc_l in s:
                return True
            base = s.split(' (')[0].split(' - ')[0].strip()
            if bank_name_l and (s == bank_name_l or base == bank_name_l):
                return True
            if bank_alt_l and (s == bank_alt_l or base == bank_alt_l):
                return True
            if bank_name_l and bank_acc_l and (
                s == f"{bank_name_l} ({bank_acc_l})" or s == f"{bank_name_l} - {bank_acc_l}"
            ):
                return True
            return False

        def _parse_notes(raw_notes):
            meta = {}
            clean_note = ''
            if not raw_notes:
                return meta, clean_note
            lines = str(raw_notes).split('\n')
            first = lines[0].strip()
            if first.startswith('{'):
                try:
                    meta = json.loads(first)
                except Exception:
                    meta = {}
                rest = '\n'.join(lines[1:]).strip()
                clean_note = str(meta.get('userNote') or '').strip() or rest
            else:
                clean_note = str(raw_notes).strip()
            return meta, clean_note

        def _matches_bank_for_tx(tx_bank_id, meta, cheque_bank, is_inflow):
            # 1. Explicit ForeignKey takes highest priority
            if tx_bank_id is not None:
                return tx_bank_id == bank.id

            # 2. Explicit metadata bank ID takes next priority
            meta_bid = meta.get('bankId') or meta.get('bank_id') or meta.get('bankAccountId') or meta.get('bank_account_id')
            if meta_bid not in (None, ''):
                return str(meta_bid).strip() == bank_id_str

            # 3. Shop-bank name fields
            if is_inflow:
                shop_candidates = [meta.get('receiverShopBank'), meta.get('selectedShopBank')]
            else:
                shop_candidates = [meta.get('selectedShopBank'), meta.get('receiverShopBank')]

            non_empty_shop = [c for c in shop_candidates if c and str(c).strip()]
            if non_empty_shop:
                return any(_name_matches(c) for c in non_empty_shop)

            # 4. Fallback to bankName / cheque_bank
            for fallback in [meta.get('bankName'), cheque_bank]:
                if _name_matches(fallback):
                    return True
            return False

        bank_pm_set = {'bank', 'banktobank', 'bank_to_bank', 'mobile_banking', 'mobile', 'bkash', 'nagad', 'rocket', 'cheque', 'check'}
        entries = []

        # 1. Transactions
        tx_qs = (
            Transaction.objects
            .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
            .exclude(notes__contains='isHistoricalLedger')
            .order_by('-created_at', '-id')
            .values(
                'id', 'invoice_no', 'party_name', 'transaction_type', 'total_amount',
                'paid_amount', 'payment_method', 'bank_account_id', 'cheque_number',
                'cheque_bank', 'cheque_status', 'notes', 'created_at'
            )
        )

        for tx in tx_qs:
            meta, clean_note = _parse_notes(tx['notes'])
            paid = float(tx['paid_amount'] or 0)
            total = float(tx['total_amount'] or 0)
            amount = paid if paid > 0 else total
            if amount <= 0:
                continue

            tx_type = (tx['transaction_type'] or '').lower()
            pm = (tx['payment_method'] or 'cash').lower()
            dt_iso = tx['created_at'].isoformat() if tx['created_at'] else ''
            ref_no = (
                tx['invoice_no']
                or meta.get('refNo')
                or meta.get('referenceNo')
                or meta.get('transactionRef')
                or tx['cheque_number']
                or meta.get('chequeNo')
                or ''
            )

            # A. Internal Balance Transfers
            is_transfer = bool(meta.get('isTransfer')) or ('ব্যালেন্স ট্রান্সফার' in (tx['notes'] or ''))
            if is_transfer:
                t_type = meta.get('transferType', '')
                src_id = meta.get('sourceBankId')
                src_name = meta.get('sourceBankName')
                tgt_id = meta.get('targetBankId')
                tgt_name = meta.get('targetBankName')

                src_match = (src_id is not None and str(src_id) == bank_id_str) or _name_matches(src_name)
                tgt_match = (tgt_id is not None and str(tgt_id) == bank_id_str) or _name_matches(tgt_name)

                if t_type == 'bank_to_cash' and src_match:
                    entries.append({
                        'id': f"tx_{tx['id']}_out",
                        'source': 'transfer',
                        'date': dt_iso,
                        'direction': 'out',
                        'amount': amount,
                        'type_label': 'ব্যাংক ➔ ক্যাশ উত্তোলন',
                        'party_name': tx['party_name'] or f"{bank.name} ➔ ক্যাশ বাক্স",
                        'reference': str(ref_no),
                        'payment_method': 'ট্রান্সফার',
                        'note': clean_note,
                    })
                elif t_type == 'cash_to_bank' and tgt_match:
                    entries.append({
                        'id': f"tx_{tx['id']}_in",
                        'source': 'transfer',
                        'date': dt_iso,
                        'direction': 'in',
                        'amount': amount,
                        'type_label': 'ক্যাশ ➔ ব্যাংক জমা',
                        'party_name': tx['party_name'] or f"ক্যাশ বাক্স ➔ {bank.name}",
                        'reference': str(ref_no),
                        'payment_method': 'ট্রান্সফার',
                        'note': clean_note,
                    })
                elif t_type == 'bank_to_bank':
                    if src_match:
                        entries.append({
                            'id': f"tx_{tx['id']}_out",
                            'source': 'transfer',
                            'date': dt_iso,
                            'direction': 'out',
                            'amount': amount,
                            'type_label': 'ব্যাংক ➔ ব্যাংক ট্রান্সফার',
                            'party_name': tx['party_name'] or f"{bank.name} ➔ {tgt_name or 'অন্য ব্যাংক'}",
                            'reference': str(ref_no),
                            'payment_method': 'ব্যাংক ট্রান্সফার',
                            'note': clean_note,
                        })
                    elif tgt_match:
                        entries.append({
                            'id': f"tx_{tx['id']}_in",
                            'source': 'transfer',
                            'date': dt_iso,
                            'direction': 'in',
                            'amount': amount,
                            'type_label': 'ব্যাংক ➔ ব্যাংক প্রাপ্তি',
                            'party_name': tx['party_name'] or f"{src_name or 'অন্য ব্যাংক'} ➔ {bank.name}",
                            'reference': str(ref_no),
                            'payment_method': 'ব্যাংক ট্রান্সফার',
                            'note': clean_note,
                        })
                continue

            # B. Regular Transactions
            if paid <= 0:
                continue

            # Must be bank/cheque/mobile_banking OR explicitly linked to bank_account
            pm_meta_l = str(meta.get('paymentMethodName') or '').strip().lower()
            is_bank_pm = (
                pm in bank_pm_set
                or pm_meta_l in bank_pm_set
                or 'bank' in pm
                or 'bank' in pm_meta_l
                or tx['bank_account_id'] == bank.id
            )
            if not is_bank_pm:
                continue

            is_inflow = tx_type in ('sale', 'payment_in', 'loan_in', 'purchase_return')
            is_outflow = tx_type in ('purchase', 'payment_out', 'sale_return')
            if not is_inflow and not is_outflow:
                continue

            # Skip duplicate labor/shipping payment_out records (tracked in Expense)
            if tx_type == 'payment_out':
                raw_n = tx['notes'] or ''
                if any(k in raw_n for k in ('isLaborExpense', 'isShippingExpense', '[লেবার খরচ পরিশোধ', 'গাড়ি ভাড়া পরিশোধ]')):
                    continue

            # Un-cleared cheques do not affect bank balance (both inflow & outflow)
            if pm in ('cheque', 'check') and tx['cheque_status'] and str(tx['cheque_status']).lower() != 'cleared':
                continue

            if not _matches_bank_for_tx(tx['bank_account_id'], meta, tx['cheque_bank'], is_inflow):
                continue

            type_labels = {
                'sale': 'বিক্রয় জমা',
                'payment_in': 'টাকা গ্রহণ (জমা)',
                'loan_in': 'লোন গ্রহণ',
                'purchase_return': 'ক্রয় রিটার্ন (ফেরত)',
                'purchase': 'ক্রয় পরিশোধ',
                'payment_out': 'টাকা প্রদান',
                'sale_return': 'বিক্রয় রিটার্ন (ফেরত)',
            }
            pm_labels = {
                'bank': 'ব্যাংক',
                'mobile_banking': 'মোবাইল ব্যাংকিং',
                'cheque': 'চেক',
                'split': 'স্প্লিট',
            }

            entries.append({
                'id': f"tx_{tx['id']}",
                'source': 'transaction',
                'date': dt_iso,
                'direction': 'in' if is_inflow else 'out',
                'amount': paid,
                'type_label': type_labels.get(tx_type, tx_type),
                'party_name': tx['party_name'] or 'সাধারণ পার্টি',
                'reference': str(ref_no),
                'payment_method': pm_labels.get(pm, meta.get('paymentMethodName') or pm or 'ব্যাংক'),
                'note': clean_note,
            })

        # 2. Expenses paid from this bank
        exp_qs = Expense.objects.all().order_by('-date', '-created_at', '-id').values(
            'id', 'title', 'category_name', 'amount', 'date',
            'payment_method', 'bank_account_id', 'reference_no', 'notes', 'created_at'
        )
        for exp in exp_qs:
            amt = float(exp['amount'] or 0)
            if amt <= 0:
                continue
            exp_pm = (exp['payment_method'] or '').strip().lower()
            meta, clean_note = _parse_notes(exp['notes'])

            matched = False
            if exp['bank_account_id'] is not None:
                matched = (exp['bank_account_id'] == bank.id)
            else:
                meta_bid = meta.get('bankId') or meta.get('bank_id')
                if meta_bid not in (None, ''):
                    matched = (str(meta_bid).strip() == bank_id_str)
                elif any(k in exp_pm for k in ('bank', 'ব্যাংক', 'cheque', 'চেক', 'mobile', 'bkash')):
                    matched = (
                        _name_matches(meta.get('selectedShopBank'))
                        or _name_matches(meta.get('bankName'))
                        or _name_matches(exp['payment_method'])
                    )

            if not matched:
                continue

            if exp['created_at'] and exp['date'] and exp['created_at'].date() == exp['date']:
                exp_dt_iso = exp['created_at'].isoformat()
            elif exp['date']:
                exp_dt_iso = f"{exp['date'].isoformat()}T00:00:00"
            elif exp['created_at']:
                exp_dt_iso = exp['created_at'].isoformat()
            else:
                exp_dt_iso = ''

            entries.append({
                'id': f"exp_{exp['id']}",
                'source': 'expense',
                'date': exp_dt_iso,
                'direction': 'out',
                'amount': amt,
                'type_label': 'খরচ পরিশোধ',
                'party_name': exp['title'] or exp['category_name'] or 'সাধারণ খরচ',
                'reference': str(exp['reference_no'] or ''),
                'payment_method': 'ব্যাংক',
                'note': clean_note,
            })

        # Sort newest first
        entries.sort(key=lambda e: e['date'] or '', reverse=True)

        total_in = sum(e['amount'] for e in entries if e['direction'] == 'in')
        total_out = sum(e['amount'] for e in entries if e['direction'] == 'out')
        in_count = sum(1 for e in entries if e['direction'] == 'in')
        out_count = sum(1 for e in entries if e['direction'] == 'out')

        opening_bal = float(bank.balance or 0)
        live_bal = round(opening_bal + total_in - total_out, 2)

        return Response({
            'bank': {
                'id': bank.id,
                'name': bank.name,
                'account_number': bank.account_number or '',
                'branch': bank.branch or '',
                'opening_balance': round(opening_bal, 2),
                'balance': live_bal,
            },
            'summary': {
                'total_in': round(total_in, 2),
                'total_out': round(total_out, 2),
                'net_flow': round(total_in - total_out, 2),
                'total_count': len(entries),
                'in_count': in_count,
                'out_count': out_count,
            },
            'entries': entries,
        }, status=status.HTTP_200_OK)

from .services import recalculate_product_stock_and_cost

class TransactionViewSet(viewsets.ModelViewSet):
    queryset = Transaction.objects.select_related('party').prefetch_related('items', 'items__product').order_by('-created_at')
    serializer_class = TransactionSerializer
    permission_classes = [RoleBasedAccessPermission]
    is_transaction_view = True

    def get_queryset(self):
        qs = super().get_queryset()
        transaction_type = self.request.query_params.get('transaction_type')
        party_id = self.request.query_params.get('party')
        cheque_status = self.request.query_params.get('cheque_status')
        search = self.request.query_params.get('search')

        if transaction_type:
            qs = qs.filter(transaction_type=transaction_type)

        if party_id:
            qs = qs.filter(party_id=party_id)

        if cheque_status:
            qs = qs.filter(cheque_status=cheque_status)

        if search:
            qs = qs.filter(
                Q(invoice_no__icontains=search) |
                Q(party_name__icontains=search) |
                Q(party_phone__icontains=search) |
                Q(cheque_number__icontains=search)
            )

        # Historical ledger entries should strictly only be visible in party-specific history/ledger views
        # Never in general orders, sales lists, transactions lists, or dashboards
        include_historical = self.request.query_params.get('include_historical')
        if include_historical == 'false':
            qs = qs.exclude(notes__contains='isHistoricalLedger')
        elif include_historical != 'true' and not party_id:
            qs = qs.exclude(notes__contains='isHistoricalLedger')

        return qs

    def list(self, request, *args, **kwargs):
        cache_key = f"tx::{request.GET.urlencode()}"
        for_shell = request.query_params.get('for_shell') == 'true'
        dashboard_window = request.query_params.get('dashboard_window') == 'true'
        is_paginated = request.query_params.get('paginated') == 'true'
        invoices_only = request.query_params.get('invoices_only') == 'true'

        def _build():
            bn_to_en = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')
            local_tz = timezone.get_current_timezone()

            qs = self.filter_queryset(self.get_queryset()).select_related(None).prefetch_related(None)

            if dashboard_window:
                today_local = timezone.localdate(timezone.now())
                cutoff_date = min(today_local.replace(day=1), today_local - timedelta(days=7)) - timedelta(days=1)
                recent_sale_ids = list(
                    qs.filter(transaction_type='sale')
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .values_list('id', flat=True)[:10]
                )
                qs = qs.filter(Q(created_at__date__gte=cutoff_date) | Q(id__in=recent_sale_ids))

            tx_rows = list(qs.values(
                'id', 'invoice_no', 'subtotal', 'discount', 'tax',
                'total_amount', 'paid_amount', 'due_amount',
                'party_name', 'party_phone', 'site_name', 'site_address', 'site_contact',
                'transaction_type', 'status', 'payment_method',
                'cheque_number', 'cheque_bank', 'cheque_due_date', 'cheque_status',
                'notes', 'created_at', 'updated_at',
                'party_id', 'customer_site_id', 'bank_account_id'
            ))

            if is_paginated:
                # Server-side paginated mode (e.g. /invoices): returns ONLY the 10-50 rows for current page + exact global summary cards
                base_rows = []
                parsed_metas = {}
                for r in tx_rows:
                    meta = {}
                    ns = r['notes'] or ''
                    if ns.strip().startswith('{'):
                        try:
                            meta = json.loads(ns.split('\n', 1)[0])
                        except Exception:
                            meta = {}
                    if invoices_only and meta.get('isOrder') is True and not meta.get('invoiced'):
                        continue
                    parsed_metas[r['id']] = meta
                    base_rows.append(r)

                total_count = len(base_rows)
                overall_sales = sum(float(r['total_amount'] or 0) for r in base_rows)
                overall_paid = sum(float(r['paid_amount'] or 0) for r in base_rows)
                overall_due = sum(float(r['due_amount'] or 0) for r in base_rows)

                q_raw = (request.query_params.get('q') or '').strip()
                q_low = q_raw.lower()
                q_en = q_raw.translate(bn_to_en).lower()
                f_cust = (request.query_params.get('customer') or 'all').strip()
                f_eng = (request.query_params.get('engineer') or 'all').strip()
                s_date = (request.query_params.get('start_date') or '').strip()
                e_date = (request.query_params.get('end_date') or '').strip()
                f_pay_status = (request.query_params.get('payment_status') or 'all').strip()
                f_app_status = (request.query_params.get('approval_status') or 'all').strip()
                f_pay_method = (request.query_params.get('payment_method') or 'all').strip().lower()
                min_bill_s = (request.query_params.get('min_bill') or '').translate(bn_to_en).strip()
                max_bill_s = (request.query_params.get('max_bill') or '').translate(bn_to_en).strip()
                min_due_s = (request.query_params.get('min_due') or '').translate(bn_to_en).strip()
                max_due_s = (request.query_params.get('max_due') or '').translate(bn_to_en).strip()
                quick_f = (request.query_params.get('quick_filter') or 'all').strip()

                min_bill_v = float(min_bill_s) if min_bill_s and float(min_bill_s) > 0 else None
                max_bill_v = float(max_bill_s) if max_bill_s and float(max_bill_s) > 0 else None
                min_due_v = float(min_due_s) if min_due_s and float(min_due_s) > 0 else None
                max_due_v = float(max_due_s) if max_due_s and float(max_due_s) > 0 else None

                today_d = timezone.localdate(timezone.now())
                yesterday_d = today_d - timedelta(days=1)
                # JS date-fns isSameWeek defaults to Sunday start (weekStartsOn = 0)
                days_since_sunday = (today_d.weekday() + 1) % 7
                week_start_d = today_d - timedelta(days=days_since_sunday)

                filtered_rows = []
                for r in base_rows:
                    meta = parsed_metas.get(r['id']) or {}
                    eng_id = str(meta.get('engineerId') or meta.get('engineer_id') or '')
                    eng_name = str(meta.get('engineerName') or meta.get('engineer_name') or '')

                    if q_low:
                        rid_s = str(r['id']).lower()
                        inv_s = str(r['invoice_no'] or '').lower()
                        pname_s = str(r['party_name'] or 'গ্রাহক').lower()
                        pphone_s = str(r['party_phone'] or '').translate(bn_to_en).lower()
                        eng_s = eng_name.lower()
                        if not (
                            q_low in rid_s or q_en in rid_s
                            or q_low in inv_s or q_en in inv_s
                            or q_low in pname_s or q_en in pname_s
                            or q_en in pphone_s or q_raw in str(r['party_phone'] or '')
                            or q_low in eng_s
                        ):
                            continue

                    if f_cust != 'all':
                        if str(r['party_id'] or '') != f_cust and (r['party_name'] or 'গ্রাহক') != f_cust:
                            continue

                    if f_eng != 'all':
                        if eng_id != f_eng and eng_name != f_eng:
                            continue

                    ca = r['created_at']
                    item_d = ca.astimezone(local_tz).date() if (ca and timezone.is_aware(ca)) else (ca.date() if ca else None)
                    item_d_str = item_d.isoformat() if item_d else ''

                    if s_date and item_d_str and item_d_str < s_date:
                        continue
                    if e_date and item_d_str and item_d_str > e_date:
                        continue

                    tot_amt = float(r['total_amount'] or 0)
                    paid_amt = float(r['paid_amount'] or 0)
                    due_amt = float(r['due_amount'] or 0)
                    is_paid = due_amt <= 0
                    is_partial = paid_amt > 0 and due_amt > 0
                    is_unpaid = paid_amt == 0 and due_amt > 0

                    if f_pay_status != 'all':
                        if f_pay_status == 'paid' and not is_paid:
                            continue
                        if f_pay_status == 'partial' and not is_partial:
                            continue
                        if f_pay_status == 'unpaid' and not is_unpaid:
                            continue

                    if f_app_status != 'all':
                        st_v = r['status'] or 'pending'
                        is_pend = st_v in ('pending', 'draft', 'অপেক্ষমান')
                        if f_app_status == 'approved' and is_pend:
                            continue
                        if f_app_status == 'pending' and not is_pend:
                            continue

                    if f_pay_method != 'all':
                        pm_v = (r['payment_method'] or 'cash').lower()
                        if f_pay_method not in pm_v:
                            continue

                    if min_bill_v is not None and tot_amt < min_bill_v:
                        continue
                    if max_bill_v is not None and tot_amt > max_bill_v:
                        continue
                    if min_due_v is not None and due_amt < min_due_v:
                        continue
                    if max_due_v is not None and due_amt > max_due_v:
                        continue

                    if quick_f != 'all':
                        if quick_f == 'today' and item_d and item_d != today_d:
                            continue
                        if quick_f == 'yesterday' and item_d and item_d != yesterday_d:
                            continue
                        if quick_f == 'this_week' and item_d and not (week_start_d <= item_d <= week_start_d + timedelta(days=6)):
                            continue
                        if quick_f == 'this_month' and item_d and (item_d.year != today_d.year or item_d.month != today_d.month):
                            continue
                        if quick_f == 'unpaid' and not is_unpaid:
                            continue
                        if quick_f == 'partial' and not is_partial:
                            continue
                        if quick_f == 'paid' and not is_paid:
                            continue

                    filtered_rows.append(r)

                filtered_count = len(filtered_rows)
                try:
                    page = max(1, int(request.query_params.get('page') or 1))
                except Exception:
                    page = 1
                try:
                    page_size = max(1, min(500, int(request.query_params.get('page_size') or 10)))
                except Exception:
                    page_size = 10

                total_pages = max(1, (filtered_count + page_size - 1) // page_size)
                if page > total_pages:
                    page = total_pages
                start_idx = (page - 1) * page_size
                page_rows = filtered_rows[start_idx : start_idx + page_size]

                page_ids = [r['id'] for r in page_rows]
                page_items = {}
                if page_ids:
                    for it in TransactionItem.objects.filter(transaction_id__in=page_ids).values(
                        'id', 'transaction_id', 'product_id', 'product_name', 'quantity', 'price', 'unit', 'total'
                    ):
                        page_items.setdefault(it['transaction_id'], []).append({
                            'id': it['id'],
                            'product': it['product_id'],
                            'product_name': it['product_name'],
                            'quantity': float(it['quantity']) if it['quantity'] is not None else 0.0,
                            'price': float(it['price']) if it['price'] is not None else 0.0,
                            'sell_price': None,
                            'unit': it['unit'],
                            'total': float(it['total']) if it['total'] is not None else 0.0,
                        })

                results = []
                for r in page_rows:
                    ca = r['created_at']
                    ua = r['updated_at']
                    cdd = r['cheque_due_date']
                    results.append({
                        'id': r['id'],
                        'invoice_no': r['invoice_no'],
                        'subtotal': float(r['subtotal']) if r['subtotal'] is not None else 0.0,
                        'discount': float(r['discount']) if r['discount'] is not None else 0.0,
                        'tax': float(r['tax']) if r['tax'] is not None else 0.0,
                        'total_amount': float(r['total_amount']) if r['total_amount'] is not None else 0.0,
                        'paid_amount': float(r['paid_amount']) if r['paid_amount'] is not None else 0.0,
                        'due_amount': float(r['due_amount']) if r['due_amount'] is not None else 0.0,
                        'items': page_items.get(r['id'], []),
                        'party_name': r['party_name'],
                        'party_phone': r['party_phone'],
                        'site_name': r['site_name'],
                        'site_address': r['site_address'],
                        'site_contact': r['site_contact'],
                        'transaction_type': r['transaction_type'],
                        'status': r['status'],
                        'payment_method': r['payment_method'],
                        'cheque_number': r['cheque_number'],
                        'cheque_bank': r['cheque_bank'],
                        'cheque_due_date': cdd.isoformat() if cdd else None,
                        'cheque_status': r['cheque_status'],
                        'notes': r['notes'],
                        'created_at': ca.astimezone(local_tz).isoformat() if (ca and timezone.is_aware(ca)) else (ca.isoformat() if ca else None),
                        'updated_at': ua.astimezone(local_tz).isoformat() if (ua and timezone.is_aware(ua)) else (ua.isoformat() if ua else None),
                        'party': r['party_id'],
                        'customer_site': r['customer_site_id'],
                        'bank_account': r['bank_account_id'],
                    })

                payload = {
                    'results': results,
                    'page': page,
                    'pageSize': page_size,
                    'totalPages': total_pages,
                    'filteredCount': filtered_count,
                    'totalCount': total_count,
                    'totalSales': round(overall_sales, 2),
                    'totalPaid': round(overall_paid, 2),
                    'totalDue': round(overall_due, 2),
                }
                return json.dumps(payload, ensure_ascii=False).encode('utf-8')

            if for_shell:
                filtered_rows = []
                need_items_ids = []
                charge_keys = (
                    'shippingCost', 'transportCost', 'shippingPaidAmount', 'salesShippingPaidAmount',
                    'laborCost', 'laborPaidAmount',
                    'cementLaborCost', 'cementLoadingCharge', 'cementLaborRate', 'cementLoadingPaidAmount',
                    'rodLaborCost', 'rodLaborRate', 'rodLaborPaidAmount',
                    'cementUnloadingCost', 'cementUnloadingRate', 'cementUnloadingPaidAmount',
                    'rodUnloadingCost', 'rodUnloadingRate', 'rodUnloadingPaidAmount',
                )
                for r in tx_rows:
                    st = (r['status'] or '').lower().strip()
                    notes_str = r['notes'] or ''
                    meta = {}
                    if notes_str.strip().startswith('{'):
                        try:
                            meta = json.loads(notes_str.split('\n')[0])
                        except Exception:
                            meta = {}

                    # 1. Pending sales order (needs items in drawer)
                    if (
                        r['transaction_type'] == 'sale'
                        and st not in ('completed', 'invoiced', 'approved')
                        and meta.get('invoiced') is not True
                        and meta.get('isOrder') is not False
                    ):
                        filtered_rows.append(r)
                        need_items_ids.append(r['id'])
                        continue

                    if st in ('pending', 'draft', 'cancelled', 'rejected', 'অপেক্ষমান', 'বাতিল'):
                        continue

                    # 2. Active / pending cheque
                    if r['cheque_status'] not in ('cleared', 'bounced'):
                        pm = (r['payment_method'] or '').lower()
                        has_chq = (
                            pm in ('cheque', 'check', 'split')
                            or bool(r['cheque_number'])
                            or bool(r['cheque_bank'])
                            or meta.get('paymentMethodName') in ('Split', 'Cheque')
                            or bool(meta.get('chequeNo'))
                        )
                        if not has_chq:
                            try:
                                has_chq = float(meta.get('chequePaidAmount') or 0) > 0 or float(meta.get('splitChequeAmount') or 0) > 0
                            except Exception:
                                has_chq = False
                        if has_chq:
                            filtered_rows.append(r)
                            continue

                    # 3. Purchase / Sale / Sale Return with any shipping or labor charge
                    if r['transaction_type'] in ('purchase', 'sale', 'sale_return') and isinstance(meta, dict):
                        has_charge = False
                        for ck in charge_keys:
                            v = meta.get(ck)
                            if v:
                                try:
                                    if float(v) > 0:
                                        has_charge = True
                                        break
                                except Exception:
                                    pass
                        if has_charge:
                            filtered_rows.append(r)

                tx_rows = filtered_rows
                tx_ids = need_items_ids
            else:
                tx_ids = [r['id'] for r in tx_rows]

            items_by_tx = {}
            if tx_ids:
                for it in TransactionItem.objects.filter(transaction_id__in=tx_ids).values(
                    'id', 'transaction_id', 'product_id', 'product_name', 'quantity', 'price', 'unit', 'total'
                ):
                    items_by_tx.setdefault(it['transaction_id'], []).append({
                        'id': it['id'],
                        'product': it['product_id'],
                        'product_name': it['product_name'],
                        'quantity': float(it['quantity']) if it['quantity'] is not None else 0.0,
                        'price': float(it['price']) if it['price'] is not None else 0.0,
                        'sell_price': None,
                        'unit': it['unit'],
                        'total': float(it['total']) if it['total'] is not None else 0.0,
                    })

            local_tz = timezone.get_current_timezone()
            result = []
            for r in tx_rows:
                ca = r['created_at']
                ua = r['updated_at']
                cdd = r['cheque_due_date']
                result.append({
                    'id': r['id'],
                    'invoice_no': r['invoice_no'],
                    'subtotal': float(r['subtotal']) if r['subtotal'] is not None else 0.0,
                    'discount': float(r['discount']) if r['discount'] is not None else 0.0,
                    'tax': float(r['tax']) if r['tax'] is not None else 0.0,
                    'total_amount': float(r['total_amount']) if r['total_amount'] is not None else 0.0,
                    'paid_amount': float(r['paid_amount']) if r['paid_amount'] is not None else 0.0,
                    'due_amount': float(r['due_amount']) if r['due_amount'] is not None else 0.0,
                    'items': items_by_tx.get(r['id'], []),
                    'party_name': r['party_name'],
                    'party_phone': r['party_phone'],
                    'site_name': r['site_name'],
                    'site_address': r['site_address'],
                    'site_contact': r['site_contact'],
                    'transaction_type': r['transaction_type'],
                    'status': r['status'],
                    'payment_method': r['payment_method'],
                    'cheque_number': r['cheque_number'],
                    'cheque_bank': r['cheque_bank'],
                    'cheque_due_date': cdd.isoformat() if cdd else None,
                    'cheque_status': r['cheque_status'],
                    'notes': r['notes'],
                    'created_at': ca.astimezone(local_tz).isoformat() if (ca and timezone.is_aware(ca)) else (ca.isoformat() if ca else None),
                    'updated_at': ua.astimezone(local_tz).isoformat() if (ua and timezone.is_aware(ua)) else (ua.isoformat() if ua else None),
                    'party': r['party_id'],
                    'customer_site': r['customer_site_id'],
                    'bank_account': r['bank_account_id'],
                })

            return json.dumps(result, ensure_ascii=False).encode('utf-8')

        return HttpResponse(get_or_compute_live_json(cache_key, _build), content_type='application/json')

    def update(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role not in ['admin', 'manager', 'developer']:
            return Response({'detail': 'ইনভয়েস বা লেনদেন সম্পাদনা (Edit) করার অনুমতি শুধুমাত্র অ্যাডমিন, ম্যানেজার ও ডেভেলপারের রয়েছে।'}, status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role not in ['admin', 'manager', 'developer']:
            return Response({'detail': 'ইনভয়েস বা লেনদেন সম্পাদনা (Edit) করার অনুমতি শুধুমাত্র অ্যাডমিন, ম্যানেজার ও ডেভেলপারের রয়েছে।'}, status=status.HTTP_403_FORBIDDEN)
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        role = get_user_role(request.user)
        if role != 'developer':
            return Response({'detail': 'ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।'}, status=status.HTTP_403_FORBIDDEN)
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        role = get_user_role(request.user)
        if role not in ['admin', 'manager', 'developer']:
            return Response({'detail': 'ইনভয়েস অনুমোদন (Approve) করার অনুমতি শুধুমাত্র অ্যাডমিন, ম্যানেজার বা ডেভেলপারের রয়েছে।'}, status=status.HTTP_403_FORBIDDEN)
        
        instance = self.get_object()
        if instance.status in ['completed', 'approved']:
            return Response({'detail': 'ইনভয়েসটি ইতিমধ্যে অনুমোদিত হয়েছে', 'status': instance.status}, status=status.HTTP_200_OK)
        
        serializer = self.get_serializer(instance, data={'status': 'approved'}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({'detail': 'ইনভয়েস সফলভাবে অনুমোদন করা হয়েছে', 'data': serializer.data}, status=status.HTTP_200_OK)

    def perform_destroy(self, instance):
        import json
        from .serializers import recalculate_party_balances, recalculate_product_stock_and_cost
        old_party = Party.objects.filter(id=instance.party_id).first() if instance.party_id else None
        was_active = instance.status not in ['pending', 'draft', 'cancelled', 'rejected']
        old_notes = instance.notes or ''

        affected_product_ids = set(instance.items.exclude(product__isnull=True).values_list('product_id', flat=True))
        for item in instance.items.filter(product__isnull=True):
            if item.product_name:
                matched_p = Product.objects.filter(name__iexact=item.product_name.strip()).first()
                if matched_p:
                    affected_product_ids.add(matched_p.id)

        instance.delete()

        if old_party and was_active:
            recalculate_party_balances(old_party)

        if was_active and old_notes.strip().startswith('{'):
            try:
                meta_val = json.loads(old_notes.split('\n')[0])
                eng_id_val = meta_val.get('engineerId') or meta_val.get('selectedEngineerId')
                if eng_id_val and str(eng_id_val).isdigit():
                    eng_obj = Party.objects.filter(id=int(eng_id_val), party_type='engineer').first()
                    if eng_obj:
                        recalculate_party_balances(eng_obj)
            except Exception:
                pass

        if was_active:
            for pid in affected_product_ids:
                recalculate_product_stock_and_cost(pid)


class InvoiceEditLogViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = InvoiceEditLog.objects.all().order_by('-created_at', '-id')
    serializer_class = InvoiceEditLogSerializer
    permission_classes = [RoleBasedAccessPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        tx_type = self.request.query_params.get('transaction_type')
        tx_id = self.request.query_params.get('transaction_id')
        search = self.request.query_params.get('search')

        if tx_type:
            types = [t.strip() for t in tx_type.split(',') if t.strip()]
            if types:
                qs = qs.filter(transaction_type__in=types)
        if tx_id and str(tx_id).isdigit():
            qs = qs.filter(transaction_id=int(tx_id))
        if search:
            qs = qs.filter(
                Q(invoice_no__icontains=search) |
                Q(edited_by_name__icontains=search) |
                Q(summary__icontains=search) |
                Q(reason__icontains=search)
            )
        return qs[:200]

class ExpenseCategoryViewSet(viewsets.ModelViewSet):
    queryset = ExpenseCategory.objects.all().order_by('name')
    serializer_class = ExpenseCategorySerializer
    permission_classes = [RoleBasedAccessPermission]

class ExpenseViewSet(viewsets.ModelViewSet):
    queryset = Expense.objects.all().order_by('-date', '-created_at')
    serializer_class = ExpenseSerializer
    permission_classes = [RoleBasedAccessPermission]

    def create(self, request, *args, **kwargs):
        title = (request.data.get('title') or '').strip()
        date = request.data.get('date')
        amount = request.data.get('amount')

        # 1. Prevent duplicate loading/unloading or invoice-linked expenses
        if title and 'চালান #' in title:
            existing = Expense.objects.filter(title=title).order_by('-id').first()
            if existing:
                serializer = self.get_serializer(existing)
                return Response(serializer.data, status=status.HTTP_200_OK)

        # 2. Prevent rapid duplicate submissions within 60 seconds
        if title and amount:
            one_min_ago = timezone.now() - timedelta(seconds=60)
            dup = Expense.objects.filter(
                title=title,
                amount=amount,
                created_at__gte=one_min_ago
            ).first()
            if dup:
                serializer = self.get_serializer(dup)
                return Response(serializer.data, status=status.HTTP_200_OK)

        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        qs = super().get_queryset()
        category_id = self.request.query_params.get('category')
        search = self.request.query_params.get('search')

        if category_id:
            qs = qs.filter(category_id=category_id)

        if search:
            qs = qs.filter(
                Q(title__icontains=search) |
                Q(category_name__icontains=search) |
                Q(reference_no__icontains=search)
            )

        return qs

    def list(self, request, *args, **kwargs):
        cache_key = f"expenses::{request.GET.urlencode()}"

        def _build():
            qs = self.filter_queryset(self.get_queryset())
            rows = list(qs.values(
                'id', 'category_id', 'category_name', 'title', 'amount',
                'date', 'payment_method', 'bank_account_id', 'reference_no',
                'notes', 'created_at'
            ))
            local_tz = timezone.get_current_timezone()
            out = []
            for r in rows:
                d = r['date']
                ca = r['created_at']
                out.append({
                    'id': r['id'],
                    'amount': float(r['amount']) if r['amount'] is not None else 0.0,
                    'category_name': r['category_name'],
                    'title': r['title'],
                    'date': d.isoformat() if d else None,
                    'payment_method': r['payment_method'],
                    'reference_no': r['reference_no'],
                    'notes': r['notes'],
                    'created_at': ca.astimezone(local_tz).isoformat() if (ca and timezone.is_aware(ca)) else (ca.isoformat() if ca else None),
                    'category': r['category_id'],
                    'bank_account': r['bank_account_id'],
                })
            return json.dumps(out, ensure_ascii=False).encode('utf-8')

        return HttpResponse(get_or_compute_live_json(cache_key, _build), content_type='application/json')

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        expenses_data = request.data.get('expenses', [])
        if not isinstance(expenses_data, list):
            return Response({'error': 'expenses must be a list'}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(expenses_data):
                title = str(item.get('title', '')).strip()
                if not title:
                    errors.append(f"রো #{idx + 1}: খরচের বিবরণ প্রদান করা আবশ্যক।")
                    continue

                category_name = str(item.get('category_name', '') or item.get('category', 'সাধারণ খরচ') or 'সাধারণ খরচ').strip()
                cat, _ = ExpenseCategory.objects.get_or_create(name=category_name)

                try:
                    amount = Decimal(str(item.get('amount', 0) or 0))
                except Exception:
                    amount = Decimal('0.00')

                date_str = item.get('date')
                payment_method = str(item.get('payment_method', 'ক্যাশ') or 'ক্যাশ').strip()

                expense = Expense(
                    title=title,
                    category=cat,
                    category_name=cat.name,
                    amount=amount,
                    payment_method=payment_method,
                    notes=item.get('notes', '')
                )
                if date_str:
                    expense.date = date_str
                expense.save()
                created_count += 1

        return Response({
            'success': True,
            'created_count': created_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

class DashboardStatsView(APIView):
    """
    High performance server-side aggregator for instant ERP Dashboard loading.
    """
    permission_classes = [RoleBasedAccessPermission]

    def get(self, request):
        def _build():
            now = timezone.now()
            first_day_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

            # Sales aggregates (excluding pending / unapproved and historical ledger import)
            sales_qs = Transaction.objects.filter(transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
            total_sales = sales_qs.aggregate(total=Sum('total_amount'))['total'] or 0
            customer_dues = Party.objects.filter(party_type='customer').aggregate(total=Sum('total_due'))['total'] or 0
            customer_advances = Party.objects.filter(party_type='customer').aggregate(total=Sum('advance_balance'))['total'] or 0
            total_dues = customer_dues
            total_advances = customer_advances
            monthly_sales = sales_qs.filter(created_at__gte=first_day_of_month).aggregate(total=Sum('total_amount'))['total'] or 0

            # Purchase aggregates (excluding pending / unapproved)
            purchases_qs = Transaction.objects.filter(transaction_type='purchase').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
            total_purchases = purchases_qs.aggregate(total=Sum('total_amount'))['total'] or 0
            monthly_purchases = purchases_qs.filter(created_at__gte=first_day_of_month).aggregate(total=Sum('total_amount'))['total'] or 0

            # Expense aggregates
            total_expenses = Expense.objects.aggregate(total=Sum('amount'))['total'] or 0
            monthly_expenses = Expense.objects.filter(date__gte=first_day_of_month.date()).aggregate(total=Sum('amount'))['total'] or 0

            # Cash & Bank Balance (Unified real calculation)
            from .serializers import get_available_balances
            cash_balance, bank_balance = get_available_balances()
            total_cash = float(cash_balance)
            total_bank = float(bank_balance)

            # Inventory Low Stock
            low_stock_count = Product.objects.filter(stock__lte=F('min_stock')).count()
            total_products_count = Product.objects.count()

            # Last 7 Days Sales & Purchase Trend (single aggregated SQL query)
            weekly_data = []
            bn_days = {0: 'সোম', 1: 'মঙ্গল', 2: 'বুধ', 3: 'বৃহস্পতি', 4: 'শুক্র', 5: 'শনি', 6: 'রবি'}
            today = timezone.localdate(now)
            start_date = today - timedelta(days=6)
            weekly_agg = (
                Transaction.objects.filter(
                    transaction_type__in=['sale', 'purchase'],
                    created_at__date__gte=start_date,
                    created_at__date__lte=today,
                )
                .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                .annotate(day=TruncDate('created_at'))
                .values('day', 'transaction_type')
                .annotate(total=Sum('total_amount'))
            )
            sales_by_day = {}
            purchases_by_day = {}
            for row in weekly_agg:
                if row['transaction_type'] == 'sale':
                    sales_by_day[row['day']] = float(row['total'] or 0)
                elif row['transaction_type'] == 'purchase':
                    purchases_by_day[row['day']] = float(row['total'] or 0)

            for i in range(6, -1, -1):
                day_date = today - timedelta(days=i)
                day_name = bn_days[day_date.weekday()]
                weekly_data.append({
                    'name': day_name,
                    'বিক্রয়': sales_by_day.get(day_date, 0.0),
                    'ক্রয়': purchases_by_day.get(day_date, 0.0),
                })

            # Recent Transactions
            recent_txs = Transaction.objects.select_related('party').prefetch_related('items', 'items__product').order_by('-created_at')[:10]
            recent_tx_serializer = TransactionSerializer(recent_txs, many=True)

            payload = {
                'totalSales': float(total_sales),
                'monthlySales': float(monthly_sales),
                'totalPurchases': float(total_purchases),
                'monthlyPurchases': float(monthly_purchases),
                'totalDues': float(total_dues),
                'totalAdvances': float(total_advances),
                'totalExpenses': float(total_expenses),
                'monthlyExpenses': float(monthly_expenses),
                'totalCash': total_cash,
                'totalBank': total_bank,
                'lowStockCount': low_stock_count,
                'totalProductsCount': total_products_count,
                'weeklyData': weekly_data,
                'recentTransactions': recent_tx_serializer.data,
            }
            return json.dumps(payload, ensure_ascii=False, default=lambda o: float(o) if isinstance(o, Decimal) else str(o)).encode('utf-8')

        return HttpResponse(get_or_compute_live_json('dashboard_stats', _build), content_type='application/json')

class HawlatViewSet(viewsets.ModelViewSet):
    queryset = Hawlat.objects.all().order_by('-created_at')
    serializer_class = HawlatSerializer
    permission_classes = [RoleBasedAccessPermission]


# ==========================================
# AUTHENTICATION & USER MANAGEMENT API VIEWS
# ==========================================

class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        def to_en_digits(val):
            if not val:
                return ''
            val = str(val).strip()
            bn = "০১২৩৪৫৬৭৮৯"
            en = "0123456789"
            for b, e in zip(bn, en):
                val = val.replace(b, e)
            return val

        raw_id = str(
            request.data.get('email') or 
            request.data.get('username') or 
            request.data.get('identifier') or 
            ''
        ).strip()
        raw_pass = str(request.data.get('password') or '').strip()

        identifier = to_en_digits(raw_id)
        password = to_en_digits(raw_pass)

        if not identifier or not raw_pass:
            return Response({'detail': 'আপনার অনুমোদিত জিমেইল (Gmail) এবং পাসওয়ার্ড প্রদান করুন।'}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Lookup by Email / Gmail
        user = User.objects.filter(email__iexact=identifier).first() or User.objects.filter(email__iexact=raw_id).first()

        # 2. Lookup by Username (backward compatibility)
        if not user:
            user = User.objects.filter(username__iexact=identifier).first() or User.objects.filter(username__iexact=raw_id).first()

        # 3. Lookup by Profile Phone
        if not user:
            profile = UserProfile.objects.filter(phone=identifier).first() or UserProfile.objects.filter(phone=raw_id).first()
            if profile:
                user = profile.user

        # If user does not exist or has no access in the system
        if not user:
            return Response({
                'detail': 'এই জিমেইল অ্যাকাউন্টে প্রবেশের কোনো অনুমতি (অ্যাক্সেস) দেওয়া হয়নি। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করে অ্যাক্সেস নিন।'
            }, status=status.HTTP_403_FORBIDDEN)

        # If user account is deactivated / access revoked
        if not user.is_active or (hasattr(user, 'profile') and user.profile and not user.profile.is_active):
            return Response({
                'detail': 'আপনার জিমেইল অ্যাকাউন্টটির অ্যাক্সেস বন্ধ/নিষ্ক্রিয় করা হয়েছে। অ্যাডমিনের সাথে যোগাযোগ করুন।'
            }, status=status.HTTP_403_FORBIDDEN)

        # Customer portal is currently disabled in dokan-main (only Engineer Portal is active)
        if get_user_role(user) == 'customer':
            return Response({
                'detail': 'কাস্টমার পোর্টাল বর্তমানে বন্ধ রয়েছে। অনুগ্রহ করে দোকানের সাথে যোগাযোগ করুন।'
            }, status=status.HTTP_403_FORBIDDEN)

        # Check password correctness
        if not (user.check_password(raw_pass) or user.check_password(password)):
            return Response({
                'detail': 'পাসওয়ার্ড ভুল হয়েছে! সঠিক পাসওয়ার্ড দিন।'
            }, status=status.HTTP_401_UNAUTHORIZED)

        token, _ = Token.objects.get_or_create(user=user)
        serializer = UserSerializer(user)
        return Response({
            'token': token.key,
            'user': serializer.data,
            'message': 'সফলভাবে লগইন হয়েছে।'
        }, status=status.HTTP_200_OK)


class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data)

    def patch(self, request):
        user = request.user
        full_name = request.data.get('full_name')
        phone = request.data.get('phone')
        email = request.data.get('email')
        password = request.data.get('password')
        avatar = request.data.get('avatar')

        if password and str(password).strip():
            user.set_password(str(password).strip())

        if email is not None:
            clean_email = str(email).strip().lower()
            if clean_email and User.objects.filter(email__iexact=clean_email).exclude(id=user.id).exists():
                return Response({'detail': f"'{clean_email}' জিমেইলটি ইতিমধ্যে অন্য একাউন্টে ব্যবহৃত হচ্ছে।"}, status=status.HTTP_400_BAD_REQUEST)
            user.email = clean_email

        if full_name is not None:
            user.first_name = str(full_name).strip()

        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        if full_name is not None:
            profile.full_name = str(full_name).strip()
        if phone is not None:
            profile.phone = str(phone).strip()
        if avatar is not None:
            profile.avatar = avatar
        profile.save()

        return Response(UserSerializer(user).data, status=status.HTTP_200_OK)

    def put(self, request):
        return self.patch(request)


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            if hasattr(request.user, 'auth_token'):
                request.user.auth_token.delete()
        except Exception:
            pass
        logout(request)
        return Response({'message': 'সফলভাবে লগআউট হয়েছে।'}, status=status.HTTP_200_OK)


class UserManagementViewSet(viewsets.ModelViewSet):
    """
    Admin-only endpoint for managing Dokan ERP users (Admin, Manager, Viewer, Developer).
    Excludes portal-only accounts (Customer / Engineer), which are managed via Party/Portal flows.
    Allows giving Gmail access, revoking access (is_active), and assigning specific roles.
    """
    queryset = User.objects.all().order_by('-date_joined')
    serializer_class = UserSerializer
    permission_classes = [IsAdminUserOnly]

    def get_queryset(self):
        return User.objects.exclude(
            profile__role__in=['customer', 'engineer']
        ).order_by('-date_joined')

    def create(self, request, *args, **kwargs):
        email = request.data.get('email', '').strip().lower()
        username = request.data.get('username', '').strip()
        password = request.data.get('password', '').strip()
        role = request.data.get('role', 'viewer').strip()
        if role == 'staff':
            role = 'viewer'
        full_name = request.data.get('full_name', '').strip()
        phone = request.data.get('phone', '').strip()
        is_active = request.data.get('is_active', True)

        if isinstance(is_active, str):
            is_active = is_active.lower() in ('true', '1', 'yes')

        if not password:
            return Response({'detail': 'পাসওয়ার্ড প্রদান করা আবশ্যক।'}, status=status.HTTP_400_BAD_REQUEST)

        if not email and not username:
            return Response({'detail': 'অনুমোদিত জিমেইল (Gmail) অথবা ইউজারনেম দিন।'}, status=status.HTTP_400_BAD_REQUEST)

        # Check unique email
        if email and User.objects.filter(email__iexact=email).exists():
            return Response({'detail': f"'{email}' জিমেইলটি ইতিমধ্যে সিস্টেমে তালিকাভুক্ত রয়েছে।"}, status=status.HTTP_400_BAD_REQUEST)

        # Auto-generate username from email if not provided
        if not username and email:
            base_username = email.split('@')[0].replace('.', '_').replace('-', '_')
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1

        if User.objects.filter(username__iexact=username).exists():
            return Response({'detail': f"'{username}' ইউজারনেম ইতিমধ্যে ব্যবহার করা হয়েছে। অন্য নাম দিন।"}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.create_user(
            username=username,
            password=password,
            email=email,
            first_name=full_name
        )
        user.is_active = bool(is_active)

        if role == 'developer':
            user.is_staff = True
            user.is_superuser = True
        elif role == 'admin':
            user.is_staff = True
            user.is_superuser = False
        else:
            user.is_staff = False
            user.is_superuser = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.role = role
        profile.full_name = full_name
        profile.phone = phone
        avatar = request.data.get('avatar')
        if avatar is not None:
            profile.avatar = avatar
        profile.is_active = bool(is_active)
        profile.save()

        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        user = self.get_object()
        role = request.data.get('role')
        full_name = request.data.get('full_name')
        phone = request.data.get('phone')
        password = request.data.get('password')
        email = request.data.get('email')
        is_active = request.data.get('is_active')
        avatar = request.data.get('avatar')

        if password and str(password).strip():
            user.set_password(str(password).strip())

        if email is not None:
            email = email.strip().lower()
            if email and User.objects.filter(email__iexact=email).exclude(id=user.id).exists():
                return Response({'detail': f"'{email}' জিমেইলটি ইতিমধ্যে অন্য ব্যবহারকারীর জন্য ব্যবহৃত হয়েছে।"}, status=status.HTTP_400_BAD_REQUEST)
            user.email = email

        if full_name is not None:
            user.first_name = full_name.strip()

        if is_active is not None:
            if isinstance(is_active, str):
                is_active = is_active.lower() in ('true', '1', 'yes')
            user.is_active = bool(is_active)

        if role:
            if role == 'staff':
                role = 'viewer'
            if role == 'developer':
                user.is_superuser = True
                user.is_staff = True
            elif role == 'admin':
                user.is_superuser = False
                user.is_staff = True
            else:
                user.is_superuser = False
                user.is_staff = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        if role:
            profile.role = role
        if full_name is not None:
            profile.full_name = full_name.strip()
        if phone is not None:
            profile.phone = phone.strip()
        if avatar is not None:
            profile.avatar = avatar
        if is_active is not None:
            profile.is_active = bool(is_active)
        profile.save()

        return Response(UserSerializer(user).data, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        user = self.get_object()
        if user == request.user:
            return Response({'detail': 'আপনি নিজের এডমিন একাউন্ট ডিলিট করতে পারবেন না।'}, status=status.HTTP_400_BAD_REQUEST)
        user.delete()
        return Response({'detail': 'ব্যবহারকারী সফলভাবে মুছে ফেলা হয়েছে।'}, status=status.HTTP_204_NO_CONTENT)


class BackupTriggerView(APIView):
    """
    On-demand database backup trigger to Google Drive.
    Only accessible by Admin/Superuser.
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminUserOnly]

    def post(self, request):
        from .backup_utils import perform_full_backup_to_gdrive
        result = perform_full_backup_to_gdrive()
        if result.get("status") == "success":
            return Response(result, status=status.HTTP_200_OK)
        return Response(result, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class BackupStatusView(APIView):
    """
    Returns current configuration status of automated backup.
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminUserOnly]

    def get(self, request):
        import os
        folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
        has_sa_json = bool(os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip())
        has_sa_file = bool(os.environ.get("GDRIVE_SERVICE_ACCOUNT_FILE", "").strip())
        auto_enabled = os.environ.get("ENABLE_AUTO_BACKUP", "").lower() == "true"
        backup_time = os.environ.get("BACKUP_TIME_DHAKA", "00:00")
        tz = os.environ.get("BACKUP_TIMEZONE", "Asia/Dhaka")
        retention = os.environ.get("BACKUP_RETENTION_DAYS", "30")

        return Response({
            "auto_backup_enabled": auto_enabled,
            "folder_id_configured": bool(folder_id),
            "folder_id": folder_id,
            "credentials_configured": has_sa_json or has_sa_file,
            "backup_time": f"{backup_time} ({tz})",
            "retention_days": retention,
            "ready": auto_enabled and bool(folder_id) and (has_sa_json or has_sa_file)
        })


# ==========================================
# CUSTOMER & ENGINEER PORTAL (READ-ONLY)
# ==========================================

def _generate_portal_password():
    import secrets
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return 'DB' + ''.join(secrets.choice(alphabet) for _ in range(6))


def _send_portal_transactional_email(to_email, subject, plain_msg, html_msg):
    import os
    import json as _json
    import urllib.request as _urllib_request
    import urllib.error as _urllib_error
    from django.conf import settings as _settings
    from django.core.mail import send_mail

    brevo_api_key = (getattr(_settings, 'BREVO_API_KEY', '') or os.environ.get('BREVO_API_KEY', '')).strip()
    if brevo_api_key:
        sender_email = (
            getattr(_settings, 'BREVO_SENDER_EMAIL', '')
            or os.environ.get('BREVO_SENDER_EMAIL', '')
            or getattr(_settings, 'EMAIL_HOST_USER', '')
            or 'musabbinsharif321@gmail.com'
        ).strip()
        sender_name = (getattr(_settings, 'BREVO_SENDER_NAME', '') or os.environ.get('BREVO_SENDER_NAME', '') or 'Dokan ERP').strip()
        payload = _json.dumps({
            'sender': {'name': sender_name, 'email': sender_email},
            'to': [{'email': to_email}],
            'subject': subject,
            'htmlContent': html_msg,
            'textContent': plain_msg,
        }).encode('utf-8')
        req = _urllib_request.Request(
            'https://api.brevo.com/v3/smtp/email',
            data=payload,
            headers={
                'api-key': brevo_api_key,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'User-Agent': 'Dokan-ERP/1.0',
            },
            method='POST',
        )
        try:
            with _urllib_request.urlopen(req, timeout=15) as resp:
                resp.read()
        except _urllib_error.HTTPError as http_err:
            err_body = http_err.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'Brevo API HTTP {http_err.code}: {err_body}')
        return True

    if getattr(_settings, 'EMAIL_HOST_USER', '') and getattr(_settings, 'EMAIL_HOST_PASSWORD', ''):
        send_mail(
            subject=subject,
            message=plain_msg,
            from_email=getattr(_settings, 'DEFAULT_FROM_EMAIL', _settings.EMAIL_HOST_USER),
            recipient_list=[to_email],
            html_message=html_msg,
            fail_silently=False,
        )
        return True
    return False


def _send_portal_credentials_email_async(to_email, party_name, portal_label, shop_name, password=None):
    import html as _html
    import logging
    import threading

    logger = logging.getLogger(__name__)

    def _worker():
        try:
            safe_name = _html.escape(party_name or 'সম্মানিত ব্যবহারকারী')
            safe_shop = _html.escape(shop_name or 'Dokan ERP')
            safe_portal = _html.escape(portal_label)
            safe_email = _html.escape(to_email)

            if password:
                safe_pass = _html.escape(password)
                subject = f'{shop_name} — আপনার {portal_label} লগইন তথ্য'
                plain_msg = (
                    f'প্রিয় {party_name},\n\n'
                    f'{shop_name}-এর {portal_label} অ্যাকাউন্ট তৈরি করা হয়েছে।\n'
                    f'জিমেইল: {to_email}\n'
                    f'পাসওয়ার্ড: {password}\n\n'
                    f'লগইন করার পর পোর্টাল থেকেই পাসওয়ার্ড পরিবর্তন করে নিতে পারবেন।\n'
                    f'ধন্যবাদ,\n{shop_name}'
                )
                html_msg = (
                    f'<div style="font-family:Segoe UI,Arial,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #e6dcc8;border-radius:16px;background:#ffffff;color:#2e2316;">'
                    f'<h2 style="margin:0 0 8px;color:#0f293a;">{safe_shop}</h2>'
                    f'<p style="margin:0 0 16px;font-size:13px;color:#9a741c;font-weight:bold;">{safe_portal} অ্যাক্সেস</p>'
                    f'<p style="font-size:14px;line-height:1.6;">প্রিয় <strong>{safe_name}</strong>,<br/>'
                    f'{safe_shop}-এর <strong>{safe_portal}</strong>-এ আপনার অ্যাকাউন্ট চালু করা হয়েছে। নিচের তথ্য দিয়ে লগইন করে আপনার হিসাব দেখতে পারবেন:</p>'
                    f'<div style="background:#faf8f5;border:1px solid #e6dcc8;border-radius:12px;padding:16px;margin:16px 0;">'
                    f'<p style="margin:0 0 8px;font-size:14px;"><strong>জিমেইল (Login ID):</strong> {safe_email}</p>'
                    f'<p style="margin:0;font-size:16px;"><strong>পাসওয়ার্ড:</strong> <span style="background:#0f293a;color:#fde68a;padding:4px 10px;border-radius:6px;letter-spacing:1px;font-family:monospace;">{safe_pass}</span></p>'
                    f'</div>'
                    f'<p style="font-size:13px;color:#5c4c3a;">নিরাপত্তার জন্য লগইন করার পর পোর্টাল থেকেই নিজের পছন্দের পাসওয়ার্ড সেট করে নিতে পারবেন।</p>'
                    f'</div>'
                )
            else:
                subject = f'{shop_name} — আপনার {portal_label} যুক্ত করা হয়েছে'
                plain_msg = (
                    f'প্রিয় {party_name},\n\n'
                    f'আপনার বিদ্যমান অ্যাকাউন্ট ({to_email})-এর সাথে {shop_name}-এর {portal_label} যুক্ত করা হয়েছে। '
                    f'আপনার আগের পাসওয়ার্ড দিয়েই লগইন করে হিসাব দেখতে পারবেন।\n\nধন্যবাদ,\n{shop_name}'
                )
                html_msg = (
                    f'<div style="font-family:Segoe UI,Arial,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #e6dcc8;border-radius:16px;background:#ffffff;color:#2e2316;">'
                    f'<h2 style="margin:0 0 8px;color:#0f293a;">{safe_shop}</h2>'
                    f'<p style="font-size:14px;line-height:1.6;">প্রিয় <strong>{safe_name}</strong>,<br/>'
                    f'আপনার বিদ্যমান অ্যাকাউন্ট (<strong>{safe_email}</strong>)-এর সাথে <strong>{safe_shop}</strong>-এর {safe_portal} যুক্ত করা হয়েছে।</p>'
                    f'</div>'
                )

            _send_portal_transactional_email(to_email, subject, plain_msg, html_msg)
        except Exception as exc:
            logger.warning('Portal credential email failed for %s: %s', to_email, exc)

    threading.Thread(target=_worker, daemon=True).start()


def _provision_party_portal_account(party, force_reset=False):
    # Only Engineer Portal is enabled in dokan-main (Customer Portal disabled)
    if not party or party.party_type != 'engineer':
        return {'ok': False, 'message': 'বর্তমানে শুধুমাত্র ইঞ্জিনিয়ার পোর্টাল চালু রয়েছে।'}

    email = (party.email or '').strip().lower()
    if not email or '@' not in email:
        return {'ok': False, 'message': 'বৈধ ইমেইল পাওয়া যায়নি।'}

    target_role = 'engineer'
    portal_label = 'ইঞ্জিনিয়ার পোর্টাল'

    shop_settings = ShopSettings.objects.first()
    shop_name = shop_settings.business_name if shop_settings and shop_settings.business_name else 'মেসার্স দেলোয়ার এন্ড ব্রাদার্স'

    existing_user = User.objects.filter(email__iexact=email).first()
    if existing_user:
        existing_role = get_user_role(existing_user)
        if existing_role not in ('customer', 'engineer'):
            return {
                'ok': False,
                'message': 'এই জিমেইলটি ইতিমধ্যে একটি ERP অ্যাডমিন/স্টাফ অ্যাকাউন্ট হিসেবে ব্যবহৃত হচ্ছে।',
            }
        if force_reset:
            raw_password = _generate_portal_password()
            existing_user.set_password(raw_password)
            existing_user.is_active = True
            existing_user.save(update_fields=['password', 'is_active'])
            profile, _ = UserProfile.objects.get_or_create(user=existing_user)
            profile.role = target_role
            profile.is_active = True
            if not profile.full_name:
                profile.full_name = party.name
            profile.save(update_fields=['role', 'is_active', 'full_name'])
            _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=raw_password)
            return {'ok': True, 'message': f'{email}-এ নতুন পোর্টাল পাসওয়ার্ড পাঠানো হয়েছে।'}
        _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=None)
        return {'ok': True, 'message': f'{email}-এ পোর্টাল নোটিফিকেশন পাঠানো হয়েছে।'}

    raw_password = _generate_portal_password()
    base_username = email[:140]
    username = base_username
    suffix = 1
    while User.objects.filter(username__iexact=username).exists():
        username = f'{base_username[:130]}_{suffix}'
        suffix += 1

    new_user = User.objects.create_user(
        username=username,
        email=email,
        password=raw_password,
        first_name=(party.name or '')[:30],
    )
    profile, _ = UserProfile.objects.get_or_create(user=new_user)
    profile.role = target_role
    profile.full_name = party.name
    profile.phone = party.phone
    profile.is_active = True
    profile.save()

    _send_portal_credentials_email_async(email, party.name, portal_label, shop_name, password=raw_password)
    return {'ok': True, 'message': f'{email}-এ অটো-জেনারেটেড পাসওয়ার্ড পাঠানো হয়েছে।'}


class PortalMeView(APIView):
    """
    Dedicated read-only Engineer & Customer Portal endpoint for single-tenant Dokan ERP.
    Strictly scoped to Party records matching the authenticated user's email.
    Never exposes shop purchase costs, profit margins, bank balances, or other parties' data.
    """
    permission_classes = [permissions.IsAuthenticated]

    BN_MONTHS = {
        1: 'জানু', 2: 'ফেব্রু', 3: 'মার্চ', 4: 'এপ্রিল',
        5: 'মে', 6: 'জুন', 7: 'জুলাই', 8: 'আগস্ট',
        9: 'সেপ্টে', 10: 'অক্টো', 11: 'নভে', 12: 'ডিসে',
    }

    def _to_float(self, val):
        try:
            return round(float(val or 0), 2)
        except (TypeError, ValueError):
            return 0.0

    def _parse_json_meta(self, raw_text):
        if not raw_text:
            return {}
        import json as _json
        try:
            parsed = _json.loads(raw_text)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _safe_note(self, raw_text):
        if not raw_text:
            return ''
        trimmed = raw_text.strip()
        if trimmed.startswith('{') or trimmed.startswith('['):
            return ''
        return trimmed

    def _classify_material(self, product_name, unit, quantity):
        name_l = (product_name or '').lower()
        unit_l = (unit or '').lower()
        qty = self._to_float(quantity)
        if 'বস্তা' in unit_l or 'bag' in unit_l or 'সিমেন্ট' in name_l or 'cement' in name_l:
            return ('cement', qty)
        if (
            'কেজি' in unit_l or 'kg' in unit_l or 'টন' in unit_l or 'ton' in unit_l
            or 'রড' in name_l or 'rod' in name_l or 'bsrm' in name_l or 'aks' in name_l
            or 'ksrm' in name_l or 'gsrm' in name_l or 'steel' in name_l or 'mm' in name_l
        ):
            if 'টন' in unit_l or 'ton' in unit_l:
                return ('rod', round(qty * 1000.0, 2))
            return ('rod', qty)
        return ('other', qty)

    def _last_six_month_keys(self):
        now = timezone.localtime(timezone.now())
        y, m = now.year, now.month
        keys = []
        for _ in range(6):
            keys.append((y, m))
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        keys.reverse()
        return [
            (f'{yr:04d}-{mo:02d}', f'{self.BN_MONTHS.get(mo, str(mo))} {str(yr)[2:]}')
            for yr, mo in keys
        ]

    def get(self, request):
        user = request.user
        email = (user.email or '').strip().lower()
        if not email:
            return Response({'profiles': [], 'email': ''}, status=status.HTTP_200_OK)

        # Only Engineer Portal is enabled in dokan-main (Customer Portal disabled)
        parties = (
            Party.objects.filter(email__iexact=email, party_type='engineer')
            .prefetch_related('sites')
            .order_by('-created_at')
        )

        shop_settings = ShopSettings.objects.first()
        bank_accounts = []
        for b in Bank.objects.all().order_by('id'):
            if b.account_number or b.bank_name or b.name:
                bank_accounts.append({
                    'name': b.name or '',
                    'bank_name': b.bank_name or '',
                    'account_number': b.account_number or '',
                    'branch': b.branch or '',
                })

        shop_info = {
            'id': shop_settings.id if shop_settings else 1,
            'business_name': (shop_settings.business_name if shop_settings and shop_settings.business_name else 'মেসার্স দেলোয়ার এন্ড ব্রাদার্স'),
            'phone': (shop_settings.phone if shop_settings else ''),
            'address': (shop_settings.address if shop_settings else ''),
            'logo_url': (shop_settings.logo_url if shop_settings else None),
            'currency': (shop_settings.currency if shop_settings and shop_settings.currency else '৳'),
            'receipt_footer': (shop_settings.receipt_footer if shop_settings and shop_settings.receipt_footer else 'ধন্যবাদ, আবার আসবেন!'),
            'bank_accounts': bank_accounts,
        }

        month_slots = self._last_six_month_keys()
        profiles_payload = []

        for party in parties:
            if party.party_type == 'engineer':
                note_meta = self._parse_json_meta(party.note)
                rod_rate = self._to_float(note_meta.get('rodCommissionRate'))
                cement_rate = self._to_float(note_meta.get('cementCommissionRate'))
                raw_rules = note_meta.get('commissionRules')
                commission_rules = []
                if isinstance(raw_rules, list):
                    for idx, rule in enumerate(raw_rules):
                        if not isinstance(rule, dict):
                            continue
                        p_type = str(rule.get('productType') or '').strip().lower()
                        if p_type not in ('rod', 'cement'):
                            continue
                        brand = str(rule.get('brand') or '').strip()
                        category = str(rule.get('category') or '').strip()
                        r_val = self._to_float(rule.get('rate'))
                        if not brand and not category:
                            continue
                        commission_rules.append({
                            'id': str(rule.get('id') or f'rule-{idx}'),
                            'productType': p_type,
                            'brand': brand,
                            'category': category,
                            'rate': r_val,
                        })

                sales_qs = (
                    Transaction.objects.filter(transaction_type='sale')
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .exclude(notes__contains='isHistoricalLedger')
                    .order_by('-created_at')
                )

                commission_entries = []
                total_earned = 0.0
                total_rod_kg = 0.0
                total_cement_bags = 0.0
                monthly_map = {
                    mk: {'month': mk, 'label': lbl, 'commission': 0.0, 'payout': 0.0, 'rod_kg': 0.0, 'cement_bags': 0.0}
                    for mk, lbl in month_slots
                }
                client_map = {}
                unique_clients = set()
                unique_sites = set()

                for tx in sales_qs:
                    meta = self._parse_json_meta(tx.notes)
                    eng_id = meta.get('engineerId') or meta.get('selectedEngineerId')
                    if eng_id is None or str(eng_id) != str(party.id):
                        continue
                    comm = self._to_float(meta.get('engineerTotalCommission'))
                    r_kg = self._to_float(meta.get('engineerRodKg'))
                    r_rate = self._to_float(meta.get('engineerRodRate'))
                    c_bag = self._to_float(meta.get('engineerCementBags'))
                    c_rate = self._to_float(meta.get('engineerCementRate'))

                    raw_breakdown = meta.get('engineerCommissionBreakdown')
                    commission_breakdown = []
                    if isinstance(raw_breakdown, list):
                        for b_idx, item in enumerate(raw_breakdown):
                            if not isinstance(item, dict):
                                continue
                            b_type = str(item.get('productType') or '').strip().lower()
                            if b_type not in ('rod', 'cement'):
                                continue
                            b_brand = str(item.get('brand') or '').strip()
                            b_cat = str(item.get('category') or '').strip()
                            b_qty = self._to_float(item.get('quantity'))
                            b_rate = self._to_float(item.get('rate'))
                            b_amt = self._to_float(item.get('amount'))
                            if b_amt <= 0 and b_qty > 0 and b_rate > 0:
                                b_amt = round(b_qty * b_rate, 2)
                            b_unit = str(item.get('unit') or ('কেজি' if b_type == 'rod' else 'বস্তা')).strip()
                            b_label = str(item.get('label') or '').strip()
                            if not b_label:
                                parts = [p for p in [b_brand, f'({b_cat})' if b_cat else ''] if p]
                                b_label = ' '.join(parts) or ('রড' if b_type == 'rod' else 'সিমেন্ট')
                            commission_breakdown.append({
                                'key': str(item.get('key') or f'b-{b_idx}'),
                                'productType': b_type,
                                'brand': b_brand,
                                'category': b_cat,
                                'label': b_label,
                                'quantity': round(b_qty, 2),
                                'unit': b_unit,
                                'rate': b_rate,
                                'amount': round(b_amt, 2),
                            })

                    if comm <= 0:
                        if commission_breakdown:
                            comm = round(sum(item['amount'] for item in commission_breakdown), 2)
                        else:
                            comm = round((r_kg * r_rate) + (c_bag * c_rate), 2)

                    total_earned = round(total_earned + comm, 2)
                    total_rod_kg = round(total_rod_kg + r_kg, 2)
                    total_cement_bags = round(total_cement_bags + c_bag, 2)

                    local_dt = timezone.localtime(tx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        monthly_map[mk]['commission'] = round(monthly_map[mk]['commission'] + comm, 2)
                        monthly_map[mk]['rod_kg'] = round(monthly_map[mk]['rod_kg'] + r_kg, 2)
                        monthly_map[mk]['cement_bags'] = round(monthly_map[mk]['cement_bags'] + c_bag, 2)

                    cust_name = (tx.party_name or (tx.party.name if tx.party else '') or 'সাধারণ গ্রাহক').strip()
                    s_name = (tx.site_name or '').strip()
                    unique_clients.add(cust_name)
                    if s_name:
                        unique_sites.add(f'{cust_name}::{s_name}')

                    ckey = (cust_name, s_name)
                    if ckey not in client_map:
                        client_map[ckey] = {
                            'customer_name': cust_name,
                            'site_name': s_name,
                            'sales_count': 0,
                            'rod_kg': 0.0,
                            'cement_bags': 0.0,
                            'commission': 0.0,
                        }
                    client_map[ckey]['sales_count'] += 1
                    client_map[ckey]['rod_kg'] = round(client_map[ckey]['rod_kg'] + r_kg, 2)
                    client_map[ckey]['cement_bags'] = round(client_map[ckey]['cement_bags'] + c_bag, 2)
                    client_map[ckey]['commission'] = round(client_map[ckey]['commission'] + comm, 2)

                    commission_entries.append({
                        'id': tx.id,
                        'invoice_no': tx.invoice_no,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'customer_name': cust_name,
                        'site_name': s_name,
                        'rod_kg': r_kg,
                        'rod_rate': r_rate,
                        'cement_bags': c_bag,
                        'cement_rate': c_rate,
                        'commission': comm,
                        'commission_breakdown': commission_breakdown,
                    })

                payout_qs = (
                    Transaction.objects.filter(party=party, transaction_type='payment_out')
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .order_by('-created_at')
                )
                payouts = []
                total_paid = 0.0
                for ptx in payout_qs:
                    amt = self._to_float(ptx.paid_amount or ptx.total_amount)
                    total_paid = round(total_paid + amt, 2)
                    local_dt = timezone.localtime(ptx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        monthly_map[mk]['payout'] = round(monthly_map[mk]['payout'] + amt, 2)
                    payouts.append({
                        'id': ptx.id,
                        'invoice_no': ptx.invoice_no,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'amount': amt,
                        'payment_method': ptx.payment_method,
                        'note': self._safe_note(ptx.notes),
                    })

                client_breakdown = sorted(
                    client_map.values(),
                    key=lambda x: x['commission'],
                    reverse=True,
                )

                profiles_payload.append({
                    'portal_type': 'engineer',
                    'party_id': party.id,
                    'name': party.name,
                    'phone': party.phone,
                    'email': party.email,
                    'address': party.address or '',
                    'photo_url': party.photo_url or '',
                    'shop': shop_info,
                    'summary': {
                        'rod_commission_rate': rod_rate,
                        'cement_commission_rate': cement_rate,
                        'commission_rules': commission_rules,
                        'total_commission_earned': round(total_earned, 2),
                        'total_commission_paid': round(total_paid, 2),
                        'commission_due': round(total_earned - total_paid, 2),
                        'total_rod_kg': round(total_rod_kg, 2),
                        'total_cement_bags': round(total_cement_bags, 2),
                        'total_referred_sales_count': len(commission_entries),
                        'active_clients_count': len(unique_clients),
                        'active_sites_count': len(unique_sites),
                    },
                    'monthly_trend': [monthly_map[mk] for mk, _ in month_slots],
                    'client_breakdown': client_breakdown[:30],
                    'commission_entries': commission_entries[:150],
                    'payouts': payouts[:150],
                })
            else:
                site_map = {}
                sites = []
                for s in party.sites.all():
                    site_obj = {
                        'id': s.id,
                        'name': s.name,
                        'address': s.address,
                        'contact_person': s.contact_person,
                        'contact_phone': s.contact_phone,
                    }
                    sites.append(site_obj)
                    site_map[s.id] = {
                        **site_obj,
                        'total_sales': 0.0,
                        'total_paid': 0.0,
                        'total_due': 0.0,
                        'tx_count': 0,
                        'rod_kg': 0.0,
                        'cement_bags': 0.0,
                    }

                tx_qs = (
                    Transaction.objects.filter(
                        party=party,
                        transaction_type__in=['sale', 'sale_return', 'payment_in'],
                    )
                    .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
                    .prefetch_related('items')
                    .order_by('-created_at')
                )

                transactions_list = []
                pending_cheques = []
                total_paid_sum = 0.0
                total_rod_kg = 0.0
                total_cement_bags = 0.0
                total_other_items = 0
                total_invoices = 0
                monthly_map = {
                    mk: {'month': mk, 'label': lbl, 'sales': 0.0, 'paid': 0.0}
                    for mk, lbl in month_slots
                }
                running_due = self._to_float(party.total_due)

                for tx in tx_qs[:150]:
                    t_total = self._to_float(tx.total_amount)
                    t_paid = self._to_float(tx.paid_amount)
                    t_due = self._to_float(tx.due_amount)

                    if tx.transaction_type in ('sale', 'payment_in'):
                        total_paid_sum = round(total_paid_sum + t_paid, 2)

                    local_dt = timezone.localtime(tx.created_at)
                    mk = local_dt.strftime('%Y-%m')
                    if mk in monthly_map:
                        if tx.transaction_type == 'sale':
                            monthly_map[mk]['sales'] = round(monthly_map[mk]['sales'] + t_total, 2)
                            monthly_map[mk]['paid'] = round(monthly_map[mk]['paid'] + t_paid, 2)
                        elif tx.transaction_type == 'payment_in':
                            monthly_map[mk]['paid'] = round(monthly_map[mk]['paid'] + t_paid, 2)

                    items_list = []
                    tx_rod_kg = 0.0
                    tx_cement_bags = 0.0
                    for it in tx.items.all():
                        q = self._to_float(it.quantity)
                        items_list.append({
                            'product_name': it.product_name,
                            'quantity': q,
                            'unit': it.unit,
                            'price': self._to_float(it.price),
                            'total': self._to_float(it.total),
                        })
                        if tx.transaction_type == 'sale':
                            kind, val = self._classify_material(it.product_name, it.unit, q)
                            if kind == 'rod':
                                tx_rod_kg = round(tx_rod_kg + val, 2)
                            elif kind == 'cement':
                                tx_cement_bags = round(tx_cement_bags + val, 2)
                            else:
                                total_other_items += 1

                    if tx.transaction_type == 'sale':
                        total_invoices += 1
                        total_rod_kg = round(total_rod_kg + tx_rod_kg, 2)
                        total_cement_bags = round(total_cement_bags + tx_cement_bags, 2)

                    if tx.customer_site_id and tx.customer_site_id in site_map:
                        sm = site_map[tx.customer_site_id]
                        sm['tx_count'] += 1
                        if tx.transaction_type == 'sale':
                            sm['total_sales'] = round(sm['total_sales'] + t_total, 2)
                            sm['total_paid'] = round(sm['total_paid'] + t_paid, 2)
                            sm['total_due'] = round(sm['total_due'] + t_due, 2)
                            sm['rod_kg'] = round(sm['rod_kg'] + tx_rod_kg, 2)
                            sm['cement_bags'] = round(sm['cement_bags'] + tx_cement_bags, 2)
                        elif tx.transaction_type == 'payment_in':
                            sm['total_paid'] = round(sm['total_paid'] + t_paid, 2)
                            sm['total_due'] = round(max(0.0, sm['total_due'] - t_paid), 2)

                    row_running_balance = round(running_due, 2)
                    if tx.transaction_type == 'sale':
                        running_due = round(running_due - (t_total - t_paid), 2)
                    elif tx.transaction_type == 'payment_in':
                        running_due = round(running_due + t_paid, 2)
                    elif tx.transaction_type == 'sale_return':
                        running_due = round(running_due + (t_total - t_paid), 2)

                    transactions_list.append({
                        'id': tx.id,
                        'invoice_no': tx.invoice_no,
                        'transaction_type': tx.transaction_type,
                        'date': local_dt.strftime('%Y-%m-%d'),
                        'site_id': tx.customer_site_id,
                        'site_name': tx.site_name or (tx.customer_site.name if tx.customer_site else ''),
                        'site_address': tx.site_address or (tx.customer_site.address if tx.customer_site else ''),
                        'subtotal': self._to_float(tx.subtotal),
                        'discount': self._to_float(tx.discount),
                        'total_amount': t_total,
                        'paid_amount': t_paid,
                        'due_amount': t_due,
                        'running_balance': row_running_balance,
                        'payment_method': tx.payment_method,
                        'cheque_number': tx.cheque_number,
                        'cheque_bank': tx.cheque_bank,
                        'cheque_due_date': str(tx.cheque_due_date) if tx.cheque_due_date else None,
                        'cheque_status': tx.cheque_status if tx.payment_method == 'cheque' else None,
                        'note': self._safe_note(tx.notes),
                        'items': items_list,
                    })

                    if tx.payment_method == 'cheque' and tx.cheque_status == 'pending':
                        pending_cheques.append({
                            'invoice_no': tx.invoice_no,
                            'amount': self._to_float(tx.paid_amount or tx.total_amount),
                            'cheque_number': tx.cheque_number or '',
                            'cheque_bank': tx.cheque_bank or '',
                            'due_date': str(tx.cheque_due_date) if tx.cheque_due_date else None,
                        })

                profiles_payload.append({
                    'portal_type': 'customer',
                    'party_id': party.id,
                    'name': party.name,
                    'business_name': party.business_name or '',
                    'phone': party.phone,
                    'email': party.email,
                    'address': party.address or '',
                    'shop': shop_info,
                    'summary': {
                        'total_sales': self._to_float(party.total_sales),
                        'total_paid': round(total_paid_sum, 2),
                        'total_due': self._to_float(party.total_due),
                        'advance_balance': self._to_float(party.advance_balance),
                        'credit_limit': self._to_float(party.credit_limit),
                    },
                    'material_summary': {
                        'total_rod_kg': round(total_rod_kg, 2),
                        'total_cement_bags': round(total_cement_bags, 2),
                        'total_other_items': total_other_items,
                        'total_invoices': total_invoices,
                    },
                    'monthly_trend': [monthly_map[mk] for mk, _ in month_slots],
                    'sites': sites,
                    'site_summaries': list(site_map.values()),
                    'transactions': transactions_list,
                    'pending_cheques': pending_cheques,
                })

        return Response({
            'email': email,
            'role': get_user_role(user),
            'profiles': profiles_payload,
        }, status=status.HTTP_200_OK)

    def patch(self, request):
        user = request.user
        if get_user_role(user) != 'engineer':
            return Response({'detail': 'অনুমতি নেই।'}, status=status.HTTP_403_FORBIDDEN)

        email = (user.email or '').strip().lower()
        if not email:
            return Response({'detail': 'ইমেইল পাওয়া যায়নি।'}, status=status.HTTP_400_BAD_REQUEST)

        photo_url = str(request.data.get('photo_url') or '').strip()
        if photo_url and not (photo_url.startswith('data:image/') or photo_url.startswith('http://') or photo_url.startswith('https://')):
            return Response({'detail': 'সঠিক ছবি নির্বাচন করুন।'}, status=status.HTTP_400_BAD_REQUEST)
        if len(photo_url) > 3_000_000:
            return Response({'detail': 'ছবির সাইজ ২MB এর কম হতে হবে।'}, status=status.HTTP_400_BAD_REQUEST)

        Party.objects.filter(party_type='engineer', email__iexact=email).update(photo_url=photo_url)
        profile = getattr(user, 'profile', None)
        if profile:
            profile.avatar = photo_url
            profile.save(update_fields=['avatar'])

        return Response({
            'detail': 'প্রোফাইল ছবি সফলভাবে আপডেট হয়েছে।',
            'photo_url': photo_url,
        }, status=status.HTTP_200_OK)


class PortalWithdrawRequestView(APIView):
    """
    Engineer Commission Withdrawal Request workflow:
    - GET /api/portal/withdraw-requests/ (engineer): list own requests + pending_count
    - GET /api/portal/withdraw-requests/ (admin/developer/viewer): list all requests + pending_count
    - GET /api/portal/withdraw-requests/<id>/ : single request detail (for auto-fill in Payment Out)
    - POST /api/portal/withdraw-requests/ (engineer): submit a new MFS (bKash/Nagad/Rocket/Upay) or Bank withdraw request
    - PATCH /api/portal/withdraw-requests/<id>/ (admin/developer): mark request paid or rejected
    """
    permission_classes = [permissions.IsAuthenticated]

    MFS_LABELS = {
        'bkash': 'বিকাশ (bKash)',
        'nagad': 'নগদ (Nagad)',
        'rocket': 'রকেট (Rocket)',
        'upay': 'উপায় (Upay)',
    }

    def _serialize(self, req):
        local_dt = timezone.localtime(req.created_at) if timezone.is_aware(req.created_at) else req.created_at
        proc_dt = None
        if req.processed_at:
            proc_dt = (timezone.localtime(req.processed_at) if timezone.is_aware(req.processed_at) else req.processed_at).isoformat()
        return {
            'id': req.id,
            'party_id': req.party_id,
            'party_name': req.party.name,
            'party_phone': req.party.phone or '',
            'party_email': req.party.email or '',
            'amount': round(float(req.amount or 0), 2),
            'payout_channel': req.payout_channel,
            'mfs_provider': req.mfs_provider or '',
            'mfs_provider_label': self.MFS_LABELS.get(req.mfs_provider or '', ''),
            'mfs_number': req.mfs_number or '',
            'bank_name': req.bank_name or '',
            'bank_branch': req.bank_branch or '',
            'bank_account_name': req.bank_account_name or '',
            'bank_account_number': req.bank_account_number or '',
            'routing_number': req.routing_number or '',
            'note': req.note or '',
            'status': req.status,
            'paid_transaction_id': req.paid_transaction_id,
            'admin_note': req.admin_note or '',
            'created_at': local_dt.isoformat(),
            'processed_at': proc_dt,
        }

    def _get_engineer_party(self, user, requested_party_id=None):
        email = (user.email or '').strip().lower()
        if not email:
            return None
        qs = Party.objects.filter(party_type='engineer', email__iexact=email).order_by('id')
        if requested_party_id:
            p = qs.filter(id=requested_party_id).first()
            if p:
                return p
        return qs.first()

    def get(self, request, pk=None):
        role = get_user_role(request.user)

        if role == 'engineer':
            party = self._get_engineer_party(request.user, request.query_params.get('party_id'))
            if not party:
                return Response({'pending_count': 0, 'requests': []})
            qs = EngineerWithdrawRequest.objects.select_related('party').filter(party=party)
            if pk is not None:
                obj = qs.filter(id=pk).first()
                if not obj:
                    return Response({'detail': 'রিকোয়েস্ট পাওয়া যায়নি।'}, status=status.HTTP_404_NOT_FOUND)
                return Response(self._serialize(obj))
            items = list(qs[:50])
            pending_count = sum(1 for r in items if r.status == 'pending')
            return Response({
                'pending_count': pending_count,
                'requests': [self._serialize(r) for r in items],
            })

        if role in ('developer', 'admin', 'manager', 'viewer', 'staff'):
            qs = EngineerWithdrawRequest.objects.select_related('party').all()
            if pk is not None:
                obj = qs.filter(id=pk).first()
                if not obj:
                    return Response({'detail': 'রিকোয়েস্ট পাওয়া যায়নি।'}, status=status.HTTP_404_NOT_FOUND)
                return Response(self._serialize(obj))

            status_filter = (request.query_params.get('status') or '').strip()
            if status_filter in ('pending', 'paid', 'rejected'):
                qs = qs.filter(status=status_filter)

            pending_count = EngineerWithdrawRequest.objects.filter(status='pending').count()
            # Put pending first, then recent processed
            pending_list = list(qs.filter(status='pending')[:30])
            other_list = list(qs.exclude(status='pending')[:15])
            combined = pending_list + other_list
            return Response({
                'pending_count': pending_count,
                'requests': [self._serialize(r) for r in combined],
            })

        return Response({'detail': 'অনুমতি নেই।'}, status=status.HTTP_403_FORBIDDEN)

    def post(self, request):
        role = get_user_role(request.user)
        if role != 'engineer':
            return Response(
                {'detail': 'শুধুমাত্র ইঞ্জিনিয়ার পোর্টাল থেকে উত্তোলন রিকোয়েস্ট পাঠানো যাবে।'},
                status=status.HTTP_403_FORBIDDEN,
            )

        party = self._get_engineer_party(request.user, request.data.get('party_id'))
        if not party:
            return Response({'detail': 'ইঞ্জিনিয়ার প্রোফাইল পাওয়া যায়নি।'}, status=status.HTTP_404_NOT_FOUND)

        try:
            amount = Decimal(str(request.data.get('amount') or '0')).quantize(Decimal('0.01'))
        except Exception:
            return Response({'detail': 'সঠিক টাকার পরিমাণ লিখুন।'}, status=status.HTTP_400_BAD_REQUEST)

        if amount <= 0:
            return Response({'detail': 'উত্তোলনের পরিমাণ ০ টাকার বেশি হতে হবে।'}, status=status.HTTP_400_BAD_REQUEST)

        channel = (request.data.get('payout_channel') or '').strip().lower()
        if channel not in ('mfs', 'bank'):
            return Response({'detail': 'পেমেন্ট মাধ্যম (MFS অথবা Bank) নির্বাচন করুন।'}, status=status.HTTP_400_BAD_REQUEST)

        mfs_provider = ''
        mfs_number = ''
        bank_name = ''
        bank_branch = ''
        bank_account_name = ''
        bank_account_number = ''
        routing_number = ''

        if channel == 'mfs':
            mfs_provider = (request.data.get('mfs_provider') or '').strip().lower()
            mfs_number = (request.data.get('mfs_number') or '').strip()
            if mfs_provider not in ('bkash', 'nagad', 'rocket', 'upay'):
                return Response({'detail': 'বিকাশ, নগদ, রকেট বা উপায় নির্বাচন করুন।'}, status=status.HTTP_400_BAD_REQUEST)
            digits_only = ''.join(ch for ch in mfs_number if ch.isdigit())
            if len(digits_only) < 11:
                return Response({'detail': 'সঠিক ১১ সংখ্যার মোবাইল ব্যাংকিং নম্বর দিন।'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            bank_name = (request.data.get('bank_name') or '').strip()
            bank_branch = (request.data.get('bank_branch') or '').strip()
            bank_account_name = (request.data.get('bank_account_name') or '').strip()
            bank_account_number = (request.data.get('bank_account_number') or '').strip()
            routing_number = (request.data.get('routing_number') or '').strip()
            if not bank_name:
                return Response({'detail': 'ব্যাংকের নাম প্রদান করুন।'}, status=status.HTTP_400_BAD_REQUEST)
            if not bank_account_name:
                return Response({'detail': 'অ্যাকাউন্ট হোল্ডারের নাম প্রদান করুন।'}, status=status.HTTP_400_BAD_REQUEST)
            if not bank_account_number:
                return Response({'detail': 'ব্যাংক অ্যাকাউন্ট নম্বর প্রদান করুন।'}, status=status.HTTP_400_BAD_REQUEST)

        note = (request.data.get('note') or '').strip()[:500]

        obj = EngineerWithdrawRequest.objects.create(
            party=party,
            amount=amount,
            payout_channel=channel,
            mfs_provider=mfs_provider,
            mfs_number=mfs_number,
            bank_name=bank_name,
            bank_branch=bank_branch,
            bank_account_name=bank_account_name,
            bank_account_number=bank_account_number,
            routing_number=routing_number,
            note=note,
            status='pending',
        )
        return Response(self._serialize(obj), status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        role = get_user_role(request.user)
        if role not in ('developer', 'admin', 'manager'):
            return Response({'detail': 'এই অ্যাকশনের অনুমতি শুধুমাত্র অ্যাডমিন/ম্যানেজার/ডেভেলপারের রয়েছে।'}, status=status.HTTP_403_FORBIDDEN)

        obj = EngineerWithdrawRequest.objects.select_related('party').filter(id=pk).first()
        if not obj:
            return Response({'detail': 'উত্তোলন রিকোয়েস্ট পাওয়া যায়নি।'}, status=status.HTTP_404_NOT_FOUND)

        new_status = (request.data.get('status') or '').strip().lower()
        if new_status in ('pending', 'paid', 'rejected'):
            obj.status = new_status
            if new_status in ('paid', 'rejected'):
                obj.processed_at = timezone.now()
            else:
                obj.processed_at = None

        if 'admin_note' in request.data:
            obj.admin_note = str(request.data.get('admin_note') or '').strip()[:500]

        paid_tx_id = request.data.get('paid_transaction_id')
        if paid_tx_id:
            tx = Transaction.objects.filter(id=paid_tx_id).first()
            if tx:
                obj.paid_transaction = tx

        obj.save()
        return Response(self._serialize(obj), status=status.HTTP_200_OK)







