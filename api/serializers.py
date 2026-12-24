from decimal import Decimal
from rest_framework import serializers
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
    InvoiceEditLog
)

class ShopSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShopSettings
        fields = '__all__'

BN_TO_EN_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')

def normalize_bengali_digits(val):
    if val is None:
        return val
    return str(val).translate(BN_TO_EN_DIGITS)

class CustomerSiteSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)

    class Meta:
        model = CustomerSite
        fields = '__all__'

    def to_internal_value(self, data):
        if isinstance(data, dict):
            mutable_data = data.copy()
            if 'contact_phone' in mutable_data and mutable_data['contact_phone'] is not None:
                mutable_data['contact_phone'] = normalize_bengali_digits(mutable_data['contact_phone'])
            return super().to_internal_value(mutable_data)
        return super().to_internal_value(data)


def recalculate_party_balances(party):
    if not party:
        return
    import json
    from django.db.models import Sum
    from decimal import Decimal
    
    is_supplier = (party.party_type in ['supplier', 'both'])
    is_engineer = (party.party_type == 'engineer')
    
    if is_supplier:
        purchases = Transaction.objects.filter(party=party, transaction_type='purchase').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
        purchases_tot = Decimal('0.00')
        for p_tx in purchases:
            amt = Decimal(str(p_tx.total_amount or 0))
            if p_tx.notes and p_tx.notes.strip().startswith('{'):
                try:
                    meta = json.loads(p_tx.notes.split('\n')[0])
                    ship_payer = meta.get('shippingPayer', 'shop')
                    labor_payer = meta.get('laborPayer', 'shop')
                    ship = Decimal(str(meta.get('shippingCost') or meta.get('shipping_cost') or meta.get('transportCost') or 0)) if ship_payer != 'supplier' else Decimal('0.00')
                    lab = Decimal(str(meta.get('laborCost') or meta.get('labor_cost') or 0)) if labor_payer != 'supplier' else Decimal('0.00')
                    amt = max(Decimal('0.00'), amt - (ship + lab))
                except Exception:
                    pass
            purchases_tot += amt

        purchases_paid = purchases.aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
        payments_agg = Transaction.objects.filter(party=party, transaction_type='payment_out').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(p=Sum('paid_amount'), d=Sum('discount'))
        payments_tot = (payments_agg['p'] or Decimal('0.00')) + (payments_agg['d'] or Decimal('0.00'))
        returns_agg = Transaction.objects.filter(party=party, transaction_type='purchase_return').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(r=Sum('total_amount'), p=Sum('paid_amount'))
        returns_tot = returns_agg['r'] or Decimal('0.00')
        returns_refund_received = returns_agg['p'] or Decimal('0.00')
        net_purchase_returns = returns_tot - returns_refund_received
        loans_tot = Transaction.objects.filter(party=party, transaction_type='loan_in').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        
        net_balance = (party.opening_balance or Decimal('0.00')) + purchases_tot + loans_tot - purchases_paid - payments_tot - net_purchase_returns
        party.total_purchases = purchases_tot
    elif is_engineer:
        payments_agg = Transaction.objects.filter(party=party, transaction_type__in=['payment_out', 'payment_in', 'payment', 'expense']).exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(p=Sum('paid_amount'), d=Sum('discount'))
        payments_tot = (payments_agg['p'] or Decimal('0.00')) + (payments_agg['d'] or Decimal('0.00'))
        
        # Calculate sales commission earned by this engineer
        sales_with_eng = Transaction.objects.filter(transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).filter(notes__contains=str(party.id))
        total_comm = Decimal('0.00')
        for s in sales_with_eng:
            if s.notes and s.notes.strip().startswith('{'):
                try:
                    meta = json.loads(s.notes.split('\n')[0])
                    eng_id = meta.get('engineerId') or meta.get('selectedEngineerId')
                    if str(eng_id) == str(party.id):
                        comm = Decimal(str(meta.get('engineerTotalCommission') or 0))
                        if comm == 0:
                            r_kg = Decimal(str(meta.get('engineerRodKg') or 0))
                            r_rate = Decimal(str(meta.get('engineerRodRate') or 0))
                            c_bag = Decimal(str(meta.get('engineerCementBags') or 0))
                            c_rate = Decimal(str(meta.get('engineerCementRate') or 0))
                            comm = (r_kg * r_rate) + (c_bag * c_rate)
                        total_comm += comm
                except Exception:
                    pass

        net_balance = (party.opening_balance or Decimal('0.00')) + total_comm - payments_tot
        party.total_sales = total_comm
    else:
        sales_tot = Transaction.objects.filter(party=party, transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        sales_paid = Transaction.objects.filter(party=party, transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
        payments_agg = Transaction.objects.filter(party=party, transaction_type='payment_in').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(p=Sum('paid_amount'), d=Sum('discount'))
        payments_tot = (payments_agg['p'] or Decimal('0.00')) + (payments_agg['d'] or Decimal('0.00'))
        payments_out_agg = Transaction.objects.filter(party=party, transaction_type='payment_out').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
        returns = Transaction.objects.filter(party=party, transaction_type='sale_return').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
        returns_tot = Decimal('0.00')
        returns_refund_paid = Decimal('0.00')
        for r_tx in returns:
            amt = Decimal(str(r_tx.total_amount or 0))
            if r_tx.notes and r_tx.notes.strip().startswith('{'):
                try:
                    meta = json.loads(r_tx.notes.split('\n')[0])
                    cust_charges = Decimal(str(meta.get('customerPayableCharges') or 0))
                    if cust_charges > 0:
                        amt = max(Decimal('0.00'), amt - cust_charges)
                except Exception:
                    pass
            returns_tot += amt
            returns_refund_paid += Decimal(str(r_tx.paid_amount or 0))
        net_returns_adjusted = returns_tot - returns_refund_paid
        
        net_balance = (party.opening_balance or Decimal('0.00')) + sales_tot - sales_paid - payments_tot + payments_out_agg - net_returns_adjusted
        party.total_sales = sales_tot

    if net_balance >= Decimal('0.00'):
        party.total_due = net_balance
        party.advance_balance = Decimal('0.00')
    else:
        party.total_due = Decimal('0.00')
        party.advance_balance = abs(net_balance)
        
    update_fields = ['total_sales', 'total_purchases', 'total_due', 'advance_balance'] if is_supplier else ['total_sales', 'total_due', 'advance_balance']
    party.save(update_fields=update_fields)

class PartySerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    sites = CustomerSiteSerializer(many=True, read_only=True)
    
    class Meta:
        model = Party
        fields = '__all__'

    def to_internal_value(self, data):
        if isinstance(data, dict):
            mutable_data = data.copy()
            for key in ['phone', 'alt_phone', 'opening_balance', 'credit_limit', 'discount_percent', 'credit_days', 'postcode', 'nid', 'tin_number', 'bank_account_number', 'routing_number']:
                if key in mutable_data and mutable_data[key] is not None:
                    mutable_data[key] = normalize_bengali_digits(mutable_data[key])
            return super().to_internal_value(mutable_data)
        return super().to_internal_value(data)

class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = '__all__'

class ProductSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    category_detail = CategorySerializer(source='category', read_only=True)

    class Meta:
        model = Product
        fields = '__all__'

class BankSerializer(serializers.ModelSerializer):
    class Meta:
        model = Bank
        fields = '__all__'

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        summary_map = get_banks_live_summary()
        info = summary_map.get(instance.id)
        opening = float(instance.balance or 0)
        if info:
            rep['opening_balance'] = round(float(info['opening_balance']), 2)
            rep['total_in'] = round(float(info['total_in']), 2)
            rep['total_out'] = round(float(info['total_out']), 2)
            rep['current_balance'] = round(float(info['current_balance']), 2)
            rep['balance'] = round(float(info['current_balance']), 2)
        else:
            rep['opening_balance'] = round(opening, 2)
            rep['total_in'] = 0.0
            rep['total_out'] = 0.0
            rep['current_balance'] = round(opening, 2)
            rep['balance'] = round(opening, 2)
        return rep

class RoundedDecimalField(serializers.DecimalField):
    def to_internal_value(self, data):
        if data is None or data == '':
            return None
        try:
            cleaned = normalize_bengali_digits(data)
            val = Decimal(str(cleaned))
            rounded_val = val.quantize(Decimal('0.01'))
            return super().to_internal_value(rounded_val)
        except Exception:
            return super().to_internal_value(data)

class TransactionItemSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    quantity = RoundedDecimalField(max_digits=10, decimal_places=2, required=False)
    price = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    total = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    sell_price = RoundedDecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)

    class Meta:
        model = TransactionItem
        fields = ['id', 'product', 'product_name', 'quantity', 'price', 'sell_price', 'unit', 'total']

import re

import re

def normalize_bn_en_digits(text):
    if not text:
        return ""
    bn_digits = '০১২৩৪৫৬৭৮৯'
    en_digits = '0123456789'
    res = text
    for b, e in zip(bn_digits, en_digits):
        res = res.replace(b, e)
    return res

def find_or_create_product_for_purchase(item_name, unit, price, brand_param=None, sell_price=None):
    from .models import Product, Category
    if not item_name or not item_name.strip():
        return None

    raw_name = item_name.strip()
    # Remove duplicate consecutive repeating words e.g. "সিমেন্ট সিমেন্ট" -> "সিমেন্ট"
    cleaned_name = re.sub(r'(\b\S+\b)(?:\s+\1)+', r'\1', raw_name, flags=re.IGNORECASE)
    cleaned_norm = normalize_bn_en_digits(cleaned_name.lower())

    # 1. Direct Name Match or Cleaned Name Match
    exact_match = Product.objects.filter(name__iexact=raw_name).first() or Product.objects.filter(name__iexact=cleaned_name).first()
    if exact_match:
        return exact_match

    # Extract MM (Rod)
    mm_match = re.search(r'(\b\d{1,2}(?:\.\d+)?)\s*(?:mm|মিমি|মিলি)\b', cleaned_norm)
    mm_val = (mm_match.group(1) + 'mm') if mm_match else None
    if not mm_val and ('rod' in cleaned_norm or 'রড' in cleaned_norm):
        size_num = re.search(r'\b(8|10|12|16|20|22|25|32)\b', cleaned_norm)
        if size_num:
            mm_val = size_num.group(1) + 'mm'

    # Extract Size (Ring/Angle)
    size_match = re.search(r'(\d+(?:\.\d+)?(?:\s*["\']|\s*inch|\s*ইঞ্চি|\s*x\s*\d+|\s*×\s*\d+)?)\b', cleaned_norm)
    size_val = size_match.group(1) if size_match else None

    # Detect Brand dictionary in Bengali and English
    brand_dictionary = {
        'shah': ['shah', 'শাহ'],
        'bsrm': ['bsrm', 'বিএসআরএম', 'বি এস আর এম'],
        'ksrm': ['ksrm', 'কেএসআরএম', 'কে এস আর এম'],
        'aks': ['aks', 'একেএস', 'এ কে এস'],
        'gph': ['gph', 'জিপিএইচ', 'জি পি এইচ'],
        'anwar': ['anwar', 'আনোয়ার'],
        'seven rings': ['seven rings', 'sevenring', 'সেভেন রিংস', 'সেভেন রিং'],
        'supercream': ['supercream', 'সুপারক্রিম', 'সুপারক্যাপ'],
        'holcim': ['holcim', 'হোলসিম'],
        'fresh': ['fresh', 'ফ্রেশ'],
        'premier': ['premier', 'প্রিমিয়ার'],
        'crown': ['crown', 'ক্রাউন'],
        'akij': ['akij', 'আকিজ'],
        'king brand': ['king brand', 'কিং ব্র্যান্ড'],
        'rrm': ['rrm', 'আরআরএম', 'আর আর এম']
    }

    matched_brand_key = None
    matched_brand_tokens = []
    for brand_key, aliases in brand_dictionary.items():
        if any(alias in cleaned_norm for alias in aliases):
            matched_brand_key = brand_key
            matched_brand_tokens = aliases
            break

    # Determine Category Head
    if 'rod' in cleaned_norm or 'রড' in cleaned_norm or mm_val:
        category_head = 'রড'
    elif 'cement' in cleaned_norm or 'সিমেন্ট' in cleaned_norm or any(alias in cleaned_norm for alias in brand_dictionary['shah'] + brand_dictionary['seven rings'] + brand_dictionary['holcim'] + brand_dictionary['fresh']):
        category_head = 'সিমেন্ট'
    elif 'ring' in cleaned_norm or 'রিং' in cleaned_norm or 'angle' in cleaned_norm or 'অ্যাঙ্গেল' in cleaned_norm:
        category_head = 'রিং'
    else:
        category_head = 'অন্যান্য'

    candidate_qs = Product.objects.all()

    # Match existing products
    for prod in candidate_qs:
        p_name_norm = normalize_bn_en_digits(prod.name.lower())
        p_brand_norm = normalize_bn_en_digits((prod.brand or '').lower())
        p_combined = f"{p_name_norm} {p_brand_norm}"

        # Check if product names normalized match
        clean_p_name = re.sub(r'(\b\S+\b)(?:\s+\1)+', r'\1', prod.name, flags=re.IGNORECASE)
        if cleaned_name.lower() == clean_p_name.lower():
            return prod

        if category_head == 'সিমেন্ট':
            is_item_opc = 'opc' in cleaned_norm
            is_item_pcc = 'pcc' in cleaned_norm
            is_prod_opc = 'opc' in p_combined
            is_prod_pcc = 'pcc' in p_combined

            # If item explicitly specifies OPC or PCC, it cannot conflict with product's type
            if is_item_opc and is_prod_pcc:
                continue
            if is_item_pcc and is_prod_opc:
                continue

            # Strict cement sub-brand / variant definitions
            cement_variants = [
                ('supercrete plus', ['supercrete plus', 'সুপারক্রিট প্লাস', 'সুপার ক্রিট প্লাস']),
                ('supercrete', ['supercrete', 'সুপারক্রিট', 'সুপার ক্রিট']),
                ('strong structure', ['strong structure', 'স্ট্রং স্ট্রাকচার', 'স্ট্রংস্ট্রাকচার']),
                ('coastal guard', ['coastal guard', 'কোস্টাল গার্ড', 'কোস্টালগার্ড']),
                ('waterprotect', ['waterprotect', 'water protect', 'ওয়াটারপ্রোটেক্ট', 'ওয়াটারপ্রোটেক্ট', 'ওয়াটার প্রোটেক্ট']),
                ('king brand', ['king brand', 'কিং ব্র্যান্ড', 'কিংব্র্যান্ড']),
                ('gold', ['gold', 'গোল্ড']),
                ('complete', ['complete', 'কমপ্লিট']),
                ('composite', ['composite', 'কম্পোজিট']),
                ('special', ['special', 'স্পেশাল']),
            ]

            item_variant_key = None
            for v_key, v_aliases in cement_variants:
                if any(alias in cleaned_norm for alias in v_aliases):
                    item_variant_key = v_key
                    break

            if item_variant_key:
                # Target product must contain the matching variant
                v_aliases = dict(cement_variants)[item_variant_key]
                if not any(alias in p_combined for alias in v_aliases):
                    continue

                # If brand is detected, it must match
                if matched_brand_tokens and not any(alias in p_combined for alias in matched_brand_tokens):
                    continue

                # Ensure base "supercrete" does not match "supercrete plus"
                if item_variant_key == 'supercrete':
                    plus_aliases = ['plus', 'প্লাস']
                    if any(pa in p_combined for pa in plus_aliases):
                        continue

                return prod
            else:
                # Untyped cement without specific variant
                if matched_brand_tokens and any(alias in p_combined for alias in matched_brand_tokens):
                    has_other_variant = any(any(alias in p_combined for alias in v_aliases) for _, v_aliases in cement_variants)
                    if not has_other_variant:
                        return prod
                elif ('সিমেন্ট' in p_name_norm or (prod.category_name and 'সিমেন্ট' in prod.category_name)):
                    brand_word = cleaned_name.replace('সিমেন্ট', '').strip().lower()
                    if brand_word and brand_word in p_name_norm:
                        return prod

        elif category_head == 'রড':
            brand_matched = True
            if matched_brand_tokens:
                brand_matched = any(alias in p_combined for alias in matched_brand_tokens)

            mm_matched = True
            if mm_val:
                digit = mm_val.replace('mm', '')
                mm_matched = (digit in p_name_norm)

            if brand_matched and mm_matched:
                return prod

        elif category_head == 'রিং':
            brand_matched = True
            if matched_brand_tokens:
                brand_matched = any(alias in p_combined for alias in matched_brand_tokens)

            size_matched = True
            if size_val:
                size_digit = size_val.replace('"', '').replace("'", '').strip()
                size_matched = (size_digit in p_name_norm)

            if brand_matched and size_matched:
                return prod

    # If no existing product matched, create NEW product automatically with CLEANED NAME
    cat_obj = Category.objects.filter(name__iexact=category_head).first()
    if not cat_obj:
        cat_obj = Category.objects.create(name=category_head)

    sp = float(sell_price) if (sell_price and float(sell_price) > 0) else round((float(price or 0) * 1.1), 2)

    new_prod = Product.objects.create(
        name=cleaned_name,
        category=cat_obj,
        category_name=category_head,
        brand=brand_param or (matched_brand_key.upper() if matched_brand_key else ''),
        unit=unit or ('কেজি' if category_head == 'রড' else 'বস্তা' if category_head == 'সিমেন্ট' else 'পিস'),
        purchase_price=price or 0.00,
        sell_price=sp,
        stock=0.00
    )
    return new_prod


def get_banks_live_summary(exclude_tx_id=None, exclude_expense_id=None):
    if exclude_tx_id is None and exclude_expense_id is None:
        from .live_speed import get_or_compute_live_obj
        return get_or_compute_live_obj('banks_live_summary', compute_banks_live_summary)
    return compute_banks_live_summary(exclude_tx_id=exclude_tx_id, exclude_expense_id=exclude_expense_id)


def compute_banks_live_summary(exclude_tx_id=None, exclude_expense_id=None):
    """
    Single source of truth for per-bank live balances:
      current_balance = opening_balance (Bank.balance) + matched IN - matched OUT
    Covers sales, payments, loans, purchases, sale returns, internal transfers, and expenses.
    """
    import json
    from .models import Transaction, Expense, Bank

    banks = list(Bank.objects.all())
    summary = {}
    bank_matchers = []
    for b in banks:
        opening = Decimal(str(b.balance or 0))
        summary[b.id] = {
            'opening_balance': opening,
            'total_in': Decimal('0.00'),
            'total_out': Decimal('0.00'),
            'current_balance': opening,
        }
        bank_matchers.append({
            'id': b.id,
            'id_str': str(b.id),
            'name_l': (b.name or '').strip().lower(),
            'alt_l': (b.bank_name or '').strip().lower(),
            'acc_l': (b.account_number or '').strip().lower(),
        })

    if not bank_matchers:
        return summary

    def _name_matches_bank(bm, raw_val):
        if not raw_val:
            return False
        s = str(raw_val).strip().lower()
        if not s:
            return False
        acc_l = bm['acc_l']
        name_l = bm['name_l']
        alt_l = bm['alt_l']
        if acc_l and len(acc_l) >= 4 and acc_l in s:
            return True
        base = s.split(' (')[0].split(' - ')[0].strip()
        if name_l and (s == name_l or base == name_l):
            return True
        if alt_l and (s == alt_l or base == alt_l):
            return True
        if name_l and acc_l and (s == f"{name_l} ({acc_l})" or s == f"{name_l} - {acc_l}"):
            return True
        return False

    def _find_bank_id(tx_bank_id, meta, cheque_bank, is_inflow):
        # 1. Explicit ForeignKey takes highest priority
        if tx_bank_id is not None and tx_bank_id in summary:
            return tx_bank_id
        # 2. Explicit metadata bank ID
        meta_bid = meta.get('bankId') or meta.get('bank_id') or meta.get('bankAccountId') or meta.get('bank_account_id')
        if meta_bid not in (None, ''):
            s_bid = str(meta_bid).strip()
            if s_bid.isdigit() and int(s_bid) in summary:
                return int(s_bid)
        # 3. Shop-bank name fields
        shop_candidates = (
            [meta.get('receiverShopBank'), meta.get('selectedShopBank')]
            if is_inflow
            else [meta.get('selectedShopBank'), meta.get('receiverShopBank')]
        )
        non_empty_shop = [c for c in shop_candidates if c and str(c).strip()]
        if non_empty_shop:
            for bm in bank_matchers:
                if any(_name_matches_bank(bm, c) for c in non_empty_shop):
                    return bm['id']
            return None
        # 4. Fallback to bankName / cheque_bank
        for fallback in [meta.get('bankName'), cheque_bank]:
            if fallback and str(fallback).strip():
                for bm in bank_matchers:
                    if _name_matches_bank(bm, fallback):
                        return bm['id']
        return None

    def _find_transfer_bank_id(raw_id, raw_name):
        if raw_id not in (None, ''):
            s_id = str(raw_id).strip()
            if s_id.isdigit() and int(s_id) in summary:
                return int(s_id)
        if raw_name:
            for bm in bank_matchers:
                if _name_matches_bank(bm, raw_name):
                    return bm['id']
        return None

    bank_pm_set = {'bank', 'banktobank', 'bank_to_bank', 'mobile_banking', 'mobile', 'bkash', 'nagad', 'rocket', 'cheque', 'check'}

    tx_qs = (
        Transaction.objects
        .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
        .exclude(notes__contains='isHistoricalLedger')
    )
    if exclude_tx_id:
        tx_qs = tx_qs.exclude(id=exclude_tx_id)

    tx_rows = tx_qs.values_list(
        'transaction_type', 'payment_method', 'paid_amount', 'total_amount',
        'bank_account_id', 'cheque_bank', 'cheque_status', 'notes'
    )

    for tx_type_raw, pm_raw, paid_raw, total_raw, tx_bank_id, cheque_bank, chq_status, notes_raw in tx_rows:
        notes_str = notes_raw or ''
        meta = {}
        if notes_str.strip().startswith('{'):
            try:
                meta = json.loads(notes_str.split('\n')[0])
            except Exception:
                meta = {}

        paid = Decimal(str(paid_raw or 0))
        total = Decimal(str(total_raw or 0))
        tx_type = (tx_type_raw or '').lower()
        pm = (pm_raw or 'cash').lower()

        # A. Internal Balance Transfers
        is_transfer = bool(meta.get('isTransfer')) or ('ব্যালেন্স ট্রান্সফার' in notes_str)
        if is_transfer:
            amt = paid if paid > 0 else total
            if amt <= 0:
                continue
            t_type = meta.get('transferType', '')
            src_bid = _find_transfer_bank_id(meta.get('sourceBankId'), meta.get('sourceBankName'))
            tgt_bid = _find_transfer_bank_id(meta.get('targetBankId'), meta.get('targetBankName'))
            if t_type == 'bank_to_cash' and src_bid in summary:
                summary[src_bid]['total_out'] += amt
            elif t_type == 'cash_to_bank' and tgt_bid in summary:
                summary[tgt_bid]['total_in'] += amt
            elif t_type == 'bank_to_bank':
                if src_bid in summary:
                    summary[src_bid]['total_out'] += amt
                if tgt_bid in summary:
                    summary[tgt_bid]['total_in'] += amt
            continue

        if paid <= 0:
            continue

        # Exclude duplicate labor/shipping payment_out records (already counted in Expense table)
        if tx_type == 'payment_out' and (
            'isLaborExpense' in notes_str
            or 'isShippingExpense' in notes_str
            or '[লেবার খরচ পরিশোধ' in notes_str
            or 'গাড়ি ভাড়া পরিশোধ]' in notes_str
        ):
            continue

        pm_meta_l = str(meta.get('paymentMethodName') or '').strip().lower()
        is_bank_pm = (
            pm in bank_pm_set
            or pm_meta_l in bank_pm_set
            or 'bank' in pm
            or 'bank' in pm_meta_l
            or (tx_bank_id is not None and tx_bank_id in summary)
        )
        if not is_bank_pm:
            continue

        # Un-cleared cheques do not affect bank balance yet
        if pm in ('cheque', 'check') and chq_status and str(chq_status).lower() != 'cleared':
            continue

        is_inflow = tx_type in ('sale', 'payment_in', 'loan_in', 'purchase_return')
        is_outflow = tx_type in ('purchase', 'payment_out', 'sale_return')
        if not is_inflow and not is_outflow:
            continue

        matched_bid = _find_bank_id(tx_bank_id, meta, cheque_bank, is_inflow)
        if matched_bid in summary:
            if is_inflow:
                summary[matched_bid]['total_in'] += paid
            else:
                summary[matched_bid]['total_out'] += paid

    # B. Expenses paid via Bank
    exp_qs = Expense.objects.all()
    if exclude_expense_id:
        exp_qs = exp_qs.exclude(id=exclude_expense_id)

    for exp_pm_raw, exp_amt_raw, exp_bank_id, exp_notes_raw in exp_qs.values_list('payment_method', 'amount', 'bank_account_id', 'notes'):
        amt = Decimal(str(exp_amt_raw or 0))
        if amt <= 0:
            continue
        exp_pm = (exp_pm_raw or 'cash').lower()
        is_exp_bank = (
            exp_pm in bank_pm_set
            or 'bank' in exp_pm
            or (exp_bank_id is not None and exp_bank_id in summary)
        )
        if not is_exp_bank:
            continue
        exp_meta = {}
        exp_notes_str = exp_notes_raw or ''
        if exp_notes_str.strip().startswith('{'):
            try:
                exp_meta = json.loads(exp_notes_str.split('\n')[0])
            except Exception:
                exp_meta = {}
        matched_bid = _find_bank_id(exp_bank_id, exp_meta, '', False)
        if matched_bid in summary:
            summary[matched_bid]['total_out'] += amt

    for bid, info in summary.items():
        info['current_balance'] = info['opening_balance'] + info['total_in'] - info['total_out']

    return summary


def get_available_balances(exclude_tx_id=None, exclude_expense_id=None):
    if exclude_tx_id is None and exclude_expense_id is None:
        from .live_speed import get_or_compute_live_obj
        return get_or_compute_live_obj('avail_balances', _compute_available_balances)
    return _compute_available_balances(exclude_tx_id=exclude_tx_id, exclude_expense_id=exclude_expense_id)


def _compute_available_balances(exclude_tx_id=None, exclude_expense_id=None):
    from django.db.models import Sum
    from .models import Transaction, Expense, Bank

    sales_qs = Transaction.objects.filter(transaction_type='sale').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
    purchases_qs = Transaction.objects.filter(transaction_type='purchase').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
    sale_returns_qs = Transaction.objects.filter(transaction_type='sale_return').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
    p_in_qs = Transaction.objects.filter(transaction_type__in=['payment_in', 'loan_in']).exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
    p_out_qs = Transaction.objects.filter(transaction_type='payment_out').exclude(status__in=['pending', 'draft', 'cancelled', 'rejected']).exclude(notes__contains='isHistoricalLedger')
    exp_qs = Expense.objects.all()

    if exclude_tx_id:
        sales_qs = sales_qs.exclude(id=exclude_tx_id)
        purchases_qs = purchases_qs.exclude(id=exclude_tx_id)
        sale_returns_qs = sale_returns_qs.exclude(id=exclude_tx_id)
        p_in_qs = p_in_qs.exclude(id=exclude_tx_id)
        p_out_qs = p_out_qs.exclude(id=exclude_tx_id)

    if exclude_expense_id:
        exp_qs = exp_qs.exclude(id=exclude_expense_id)

    cash_in = Decimal('0.00')
    bank_in = Decimal('0.00')

    import json

    # Process all active sales and payment_in transactions using lightweight tuples
    inflow_rows = (
        list(sales_qs.values_list('payment_method', 'paid_amount', 'notes', 'cheque_status')) +
        list(p_in_qs.values_list('payment_method', 'paid_amount', 'notes', 'cheque_status'))
    )
    for pm_raw, paid_raw, notes_raw, chq_status in inflow_rows:
        pm = (pm_raw or 'cash').lower()
        paid = Decimal(str(paid_raw or 0))
        meta = {}
        if notes_raw and notes_raw.strip().startswith('{'):
            try:
                meta = json.loads(notes_raw.split('\n')[0])
            except Exception:
                meta = {}

        if pm == 'split':
            # Split: Only the cash portion enters cash immediately
            c_part = Decimal(str(meta.get('cashPaidAmount') or meta.get('splitCashAmount') or 0))
            q_part = Decimal(str(meta.get('chequePaidAmount') or meta.get('splitChequeAmount') or 0))
            if c_part == 0 and q_part == 0:
                c_part = paid
            cash_in += c_part
            # Cheque portion ONLY enters cash balance once it is cleared/cashed
            if chq_status == 'cleared':
                cash_in += q_part
        elif pm in ['cheque', 'check']:
            # Standalone cheque: ONLY enters balance once cashed/cleared
            if chq_status == 'cleared':
                cash_in += paid
        elif pm in ['bank', 'banktobank', 'mobile_banking', 'mobile', 'bkash']:
            bank_in += paid
        else: # cash
            cash_in += paid
    
    # Calculate extra shipping and labor paid in cash from active purchases
    # (Skip each item individually if already recorded in Expense table to prevent double-counting)
    covered_shipping_invoices = set()
    covered_purchase_labor_invoices = set()
    covered_cement_loading_invoices = set()
    covered_cement_unloading_invoices = set()
    covered_rod_labor_invoices = set()
    covered_rod_unloading_invoices = set()

    import re

    for e_title, e_notes in exp_qs.values_list('title', 'notes'):
        title = e_title or ''
        notes = e_notes or ''
        text = f"{title} {notes}"
        
        found_invs = set()
        # 1. Match INV-... or PUR-... or RET-... (case-insensitive)
        for inv in re.findall(r'(?:INV|PUR|RET)-[A-Za-z0-9-]+', text, re.IGNORECASE):
            inv_clean = inv.strip()
            found_invs.add(inv_clean)
            found_invs.add(inv_clean.upper())
            found_invs.add(inv_clean.lower())
        
        # 2. Match বাংলা চালান ফরম্যাট যেমন চালান #... বা চালান নং: ...
        for inv in re.findall(r'চালান(?:\s*নং)?[:\s]*#?\s*([A-Za-z0-9-]+)', text):
            inv_clean = inv.strip()
            if inv_clean:
                found_invs.add(inv_clean)
                found_invs.add(inv_clean.upper())
                found_invs.add(inv_clean.lower())
                
        # 3. Check JSON in notes
        if notes and notes.strip().startswith('{'):
            try:
                meta_e = json.loads(notes.split('\n')[0])
                for key in ['invoiceId', 'invoiceNo', 'invoice_no', 'invoice_id']:
                    val = meta_e.get(key)
                    if val:
                        s_val = str(val).strip()
                        found_invs.add(s_val)
                        found_invs.add(s_val.upper())
                        found_invs.add(s_val.lower())
            except Exception:
                pass

        for inv in found_invs:
            if 'পরিবহন' in title or 'গাড়ি ভাড়া' in title or 'ভাড়া' in title or 'isShippingExpense' in notes:
                covered_shipping_invoices.add(inv)
            if 'ক্রয়' in title or 'ক্রয়' in notes:
                if 'লেবার' in title or 'আনলোডিং' in title or 'আনলোড' in title or 'isLaborExpense' in notes:
                    covered_purchase_labor_invoices.add(inv)
            if ('রড' in title and ('আনলোডিং' in title or 'আনলোড' in title)) or 'rod_unloading' in notes:
                covered_rod_unloading_invoices.add(inv)
            elif 'আনলোডিং' in title or 'আনলোড' in title or 'cement_unloading' in notes:
                covered_cement_unloading_invoices.add(inv)
            elif 'রড' in title or 'rod_loading' in notes:
                covered_rod_labor_invoices.add(inv)
            elif 'লোডিং' in title or 'loading' in notes or 'লেবার' in title or 'isLaborExpense' in notes:
                covered_cement_loading_invoices.add(inv)

    extra_purchase_cash_out = Decimal('0.00')
    for p_inv_raw, p_notes in purchases_qs.filter(notes__startswith='{').values_list('invoice_no', 'notes'):
        try:
            meta_p = json.loads(p_notes.split('\n')[0])
            s_payer = meta_p.get('shippingPayer', 'shop')
            l_payer = meta_p.get('laborPayer', 'shop')
            
            p_inv = (p_inv_raw or '').strip()
            is_ship_covered = bool(p_inv and (p_inv in covered_shipping_invoices or p_inv.upper() in covered_shipping_invoices))
            is_labor_covered = bool(p_inv and (
                p_inv in covered_purchase_labor_invoices or p_inv.upper() in covered_purchase_labor_invoices or
                p_inv in covered_cement_unloading_invoices or p_inv.upper() in covered_cement_unloading_invoices
            ))

            s_p = Decimal('0.00')
            if s_payer != 'supplier' and not is_ship_covered:
                s_p = Decimal(str(meta_p.get('shippingPaidAmount') or (meta_p.get('shippingCost') if meta_p.get('shippingStatus') == 'paid' else 0) or 0))
                
            l_p = Decimal('0.00')
            if l_payer != 'supplier' and not is_labor_covered:
                l_p = Decimal(str(meta_p.get('laborPaidAmount') or (meta_p.get('laborCost') if meta_p.get('laborStatus') == 'paid' else 0) or 0))
                
            extra_purchase_cash_out += (s_p + l_p)
        except Exception:
            pass

    covered_invoices = covered_shipping_invoices | covered_purchase_labor_invoices | covered_cement_loading_invoices | covered_cement_unloading_invoices | covered_rod_labor_invoices | covered_rod_unloading_invoices

    # Calculate extra sales & sale return shipping, rod labor, and cement loading paid in cash from active transactions
    # (Skip each item individually if already recorded in Expense table to prevent double-counting)
    extra_sales_cash_out = Decimal('0.00')
    active_sales_like = (
        list(sales_qs.filter(notes__startswith='{').values_list('invoice_no', 'notes')) +
        list(sale_returns_qs.filter(notes__startswith='{').values_list('invoice_no', 'notes'))
    )
    for s_inv_raw, s_notes in active_sales_like:
        try:
            meta_s = json.loads(s_notes.split('\n')[0])
            s_inv = (s_inv_raw or '').strip()
            # Cement loading
            if not s_inv or (s_inv not in covered_cement_loading_invoices and s_inv.upper() not in covered_cement_loading_invoices):
                if not meta_s.get('isHistoricalLabor'):
                    c_p = Decimal(str(meta_s.get('cementLoadingPaidAmount') or (meta_s.get('cementLaborCost') if meta_s.get('cementLoadingPaid') else 0) or 0))
                    extra_sales_cash_out += c_p
            # Cement unloading
            if not s_inv or (s_inv not in covered_cement_unloading_invoices and s_inv.upper() not in covered_cement_unloading_invoices):
                if not meta_s.get('isHistoricalLabor'):
                    cu_p = Decimal(str(meta_s.get('cementUnloadingPaidAmount') or (meta_s.get('cementUnloadingCost') if meta_s.get('cementUnloadingPaid') else 0) or 0))
                    extra_sales_cash_out += cu_p
            # Rod labor loading
            if not s_inv or (s_inv not in covered_rod_labor_invoices and s_inv.upper() not in covered_rod_labor_invoices):
                if not meta_s.get('isHistoricalLabor'):
                    r_p = Decimal(str(meta_s.get('rodLaborPaidAmount') or (meta_s.get('rodLaborCost') if meta_s.get('rodLaborPaid') else 0) or 0))
                    extra_sales_cash_out += r_p
            # Rod labor unloading
            if not s_inv or (s_inv not in covered_rod_unloading_invoices and s_inv.upper() not in covered_rod_unloading_invoices):
                if not meta_s.get('isHistoricalLabor'):
                    ru_p = Decimal(str(meta_s.get('rodUnloadingPaidAmount') or (meta_s.get('rodUnloadingCost') if meta_s.get('rodUnloadingPaid') else 0) or 0))
                    extra_sales_cash_out += ru_p
            # Sales / return shipping
            if not s_inv or (s_inv not in covered_shipping_invoices and s_inv.upper() not in covered_shipping_invoices):
                if not meta_s.get('isHistoricalShipping'):
                    sh_p = Decimal(str(meta_s.get('salesShippingPaidAmount') or (meta_s.get('shippingCost') if meta_s.get('salesShippingPaid') else 0) or 0))
                    extra_sales_cash_out += sh_p
        except Exception:
            pass

    # Include all real cash payment_out transactions and expenses (Case-Insensitive)
    cash_methods = ['cash', 'Cash', 'CASH', 'split', 'Split', None, '']
    bank_methods = ['bank', 'Bank', 'BANK', 'cheque', 'Cheque', 'mobile_banking', 'mobile', 'bkash']

    filtered_p_out_qs = p_out_qs
    filtered_p_in_qs = p_in_qs
    filtered_exp_qs = exp_qs

    # Sale return cash & bank refund payments made to customers
    sale_return_cash_out = sale_returns_qs.filter(payment_method__in=cash_methods).aggregate(tot=Sum('paid_amount'))['tot'] or Decimal('0.00')
    sale_return_bank_out = sale_returns_qs.filter(payment_method__in=bank_methods).aggregate(tot=Sum('paid_amount'))['tot'] or Decimal('0.00')

    # Exclude payment_out transactions that are already recorded as separate Expenses (labor/loading/shipping) to prevent double deduction
    cash_p_out_qs = filtered_p_out_qs.exclude(notes__contains='isLaborExpense').exclude(notes__contains='isShippingExpense').exclude(notes__contains='[লেবার খরচ পরিশোধ').exclude(notes__contains='গাড়ি ভাড়া পরিশোধ]')

    cash_out = (
        (purchases_qs.filter(payment_method__in=cash_methods).aggregate(tot=Sum('paid_amount'))['tot'] or Decimal('0.00')) +
        sale_return_cash_out +
        extra_purchase_cash_out +
        extra_sales_cash_out +
        (cash_p_out_qs.filter(payment_method__in=cash_methods).aggregate(tot=Sum('paid_amount'))['tot'] or Decimal('0.00')) +
        (filtered_exp_qs.filter(payment_method__in=cash_methods).aggregate(tot=Sum('amount'))['tot'] or Decimal('0.00'))
    )
    cash_balance = cash_in - cash_out

    # Unified live bank balance = exact sum of all active banks' live current_balance
    bank_summary = get_banks_live_summary(exclude_tx_id=exclude_tx_id, exclude_expense_id=exclude_expense_id)
    bank_balance = sum((info['current_balance'] for info in bank_summary.values()), Decimal('0.00'))

    return cash_balance, bank_balance


from .services import recalculate_product_stock_and_cost


def calculate_historical_party_balance_before_tx(party, tx):
    """
    Computes the exact balance of `party` chronologically strictly prior to `tx`
    (created_at < tx.created_at, or same created_at and id < tx.id).
    Ensures editing an old invoice months later never overwrites previousBalance with today's balance.
    """
    if not party or not tx or not tx.created_at:
        return Decimal('0.00')
    import json
    from django.db.models import Sum, Q

    prior_filter = Q(created_at__lt=tx.created_at) | (Q(created_at=tx.created_at) & Q(id__lt=tx.id))
    base_qs = (
        Transaction.objects.filter(party=party)
        .filter(prior_filter)
        .exclude(id=tx.id)
        .exclude(status__in=['pending', 'draft', 'cancelled', 'rejected'])
    )

    is_supplier = party.party_type in ['supplier', 'both']
    if is_supplier and tx.transaction_type == 'purchase':
        purchases = base_qs.filter(transaction_type='purchase')
        purchases_tot = Decimal('0.00')
        for p_tx in purchases:
            amt = Decimal(str(p_tx.total_amount or 0))
            if p_tx.notes and p_tx.notes.strip().startswith('{'):
                try:
                    meta = json.loads(p_tx.notes.split('\n')[0])
                    ship_payer = meta.get('shippingPayer', 'shop')
                    labor_payer = meta.get('laborPayer', 'shop')
                    ship = Decimal(str(meta.get('shippingCost') or meta.get('shipping_cost') or meta.get('transportCost') or 0)) if ship_payer != 'supplier' else Decimal('0.00')
                    lab = Decimal(str(meta.get('laborCost') or meta.get('labor_cost') or 0)) if labor_payer != 'supplier' else Decimal('0.00')
                    amt = max(Decimal('0.00'), amt - (ship + lab))
                except Exception:
                    pass
            purchases_tot += amt

        purchases_paid = purchases.aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
        payments_agg = base_qs.filter(transaction_type='payment_out').aggregate(p=Sum('paid_amount'), d=Sum('discount'))
        payments_tot = (payments_agg['p'] or Decimal('0.00')) + (payments_agg['d'] or Decimal('0.00'))
        returns_agg = base_qs.filter(transaction_type='purchase_return').aggregate(r=Sum('total_amount'), p=Sum('paid_amount'))
        net_purchase_returns = (returns_agg['r'] or Decimal('0.00')) - (returns_agg['p'] or Decimal('0.00'))
        loans_tot = base_qs.filter(transaction_type='loan_in').aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        return (party.opening_balance or Decimal('0.00')) + purchases_tot + loans_tot - purchases_paid - payments_tot - net_purchase_returns

    sales_tot = base_qs.filter(transaction_type='sale').aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
    sales_paid = base_qs.filter(transaction_type='sale').aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
    payments_agg = base_qs.filter(transaction_type='payment_in').aggregate(p=Sum('paid_amount'), d=Sum('discount'))
    payments_tot = (payments_agg['p'] or Decimal('0.00')) + (payments_agg['d'] or Decimal('0.00'))
    payments_out_tot = base_qs.filter(transaction_type='payment_out').aggregate(p=Sum('paid_amount'))['p'] or Decimal('0.00')
    returns_tot = Decimal('0.00')
    returns_refund_paid = Decimal('0.00')
    for r_tx in base_qs.filter(transaction_type='sale_return'):
        amt = Decimal(str(r_tx.total_amount or 0))
        if r_tx.notes and r_tx.notes.strip().startswith('{'):
            try:
                meta = json.loads(r_tx.notes.split('\n')[0])
                cust_charges = Decimal(str(meta.get('customerPayableCharges') or 0))
                if cust_charges > 0:
                    amt = max(Decimal('0.00'), amt - cust_charges)
            except Exception:
                pass
        returns_tot += amt
        returns_refund_paid += Decimal(str(r_tx.paid_amount or 0))
    net_returns_adjusted = returns_tot - returns_refund_paid
    return (party.opening_balance or Decimal('0.00')) + sales_tot - sales_paid - payments_tot + payments_out_tot - net_returns_adjusted


def sync_linked_drawer_records_on_invoice_edit(instance, meta):
    """
    When an invoice with already-paid drawer shipping/labor is edited:
    - If a charge was reduced or set to 0, automatically updates/deletes the linked
      Expense & payment_out records and clamps PaidAmount so Cash Balance stays 100% accurate
      and no stale 'Overpaid' item sits in the drawer.
    - If a charge was increased above PaidAmount, marks status partial/unpaid so only the
      extra difference appears in the drawer as remaining due.
    - Updates party name in linked Expense notes if customer/supplier changed.
    """
    inv_no = (instance.invoice_no or '').strip()
    if not inv_no or not isinstance(meta, dict):
        return False

    from django.db.models import Q
    meta_changed = False
    tx_type = instance.transaction_type

    linked_expenses = list(
        Expense.objects.filter(Q(title__icontains=inv_no) | Q(notes__icontains=inv_no))
    )
    linked_pouts = list(
        Transaction.objects.filter(transaction_type='payment_out', notes__icontains=inv_no)
    )

    def _adjust_records(exp_predicate, pout_predicate, new_cost_dec):
        for exp in linked_expenses:
            if exp_predicate(exp):
                if new_cost_dec <= Decimal('0.00'):
                    exp.delete()
                else:
                    update_f = []
                    if Decimal(str(exp.amount or 0)) != new_cost_dec:
                        exp.amount = new_cost_dec
                        update_f.append('amount')
                    if update_f:
                        exp.save(update_fields=update_f)
        for po in linked_pouts:
            if pout_predicate(po):
                if new_cost_dec <= Decimal('0.00'):
                    po.delete()
                else:
                    if Decimal(str(po.total_amount or 0)) != new_cost_dec or Decimal(str(po.paid_amount or 0)) != new_cost_dec:
                        po.total_amount = new_cost_dec
                        po.paid_amount = new_cost_dec
                        po.save(update_fields=['total_amount', 'paid_amount'])

    # Update customer/supplier name inside linked Expense notes if party changed
    if instance.party_name:
        import re
        for exp in linked_expenses:
            if exp.pk and exp.notes and ('গ্রাহক:' in exp.notes or 'সাপ্লায়ার:' in exp.notes):
                updated_note = re.sub(
                    r'(গ্রাহক:\s*|সাপ্লায়ার:\s*)([^|]+)',
                    lambda m: f"{m.group(1)}{instance.party_name} ",
                    exp.notes,
                    count=1,
                )
                if updated_note != exp.notes:
                    exp.notes = updated_note
                    exp.save(update_fields=['notes'])

    if tx_type == 'purchase':
        ship_payer = meta.get('shippingPayer', 'shop')
        ship_cost = Decimal(str(meta.get('shippingCost') or meta.get('transportCost') or 0)) if ship_payer != 'supplier' else Decimal('0.00')
        ship_paid = Decimal(str(meta.get('shippingPaidAmount') if meta.get('shippingPaidAmount') is not None else (ship_cost if meta.get('shippingStatus') == 'paid' else 0)))
        if ship_paid > ship_cost:
            meta['shippingPaidAmount'] = float(ship_cost)
            meta['shippingStatus'] = 'paid' if ship_cost > 0 else 'pending'
            meta_changed = True
            _adjust_records(
                lambda e: any(k in (e.title or '') for k in ['পরিবহন', 'গাড়ি ভাড়া', 'ভাড়া']),
                lambda p: 'isShippingExpense' in (p.notes or '') or 'গাড়ি ভাড়া পরিশোধ' in (p.notes or ''),
                ship_cost,
            )
        elif ship_cost > ship_paid > Decimal('0.00') and meta.get('shippingStatus') == 'paid':
            meta['shippingStatus'] = 'partial'
            meta_changed = True

        labor_payer = meta.get('laborPayer', 'shop')
        lab_cost = Decimal(str(meta.get('laborCost') or 0)) if labor_payer != 'supplier' else Decimal('0.00')
        lab_paid = Decimal(str(meta.get('laborPaidAmount') if meta.get('laborPaidAmount') is not None else (lab_cost if meta.get('laborStatus') == 'paid' else 0)))
        if lab_paid > lab_cost:
            meta['laborPaidAmount'] = float(lab_cost)
            meta['laborStatus'] = 'paid' if lab_cost > 0 else 'pending'
            meta_changed = True
            _adjust_records(
                lambda e: any(k in (e.title or '') for k in ['আনলোডিং', 'লেবার', 'খালাস']),
                lambda p: 'isLaborExpense' in (p.notes or '') or 'লেবার খরচ পরিশোধ' in (p.notes or ''),
                lab_cost,
            )
        elif lab_cost > lab_paid > Decimal('0.00') and meta.get('laborStatus') == 'paid':
            meta['laborStatus'] = 'partial'
            meta_changed = True

    elif tx_type in ['sale', 'sale_return']:
        # 1. Sales / Return Shipping
        s_ship_cost = Decimal(str(meta.get('shippingCost') if meta.get('shippingCost') is not None else (meta.get('transportCost') or 0)))
        is_s_ship_paid = bool(meta.get('salesShippingPaid') or meta.get('shippingPaid'))
        s_ship_paid = Decimal(str(meta.get('salesShippingPaidAmount') if meta.get('salesShippingPaidAmount') is not None else (meta.get('shippingPaidAmount') if meta.get('shippingPaidAmount') is not None else (s_ship_cost if is_s_ship_paid else 0))))
        if s_ship_paid > s_ship_cost:
            meta['salesShippingPaidAmount'] = float(s_ship_cost)
            meta['shippingPaidAmount'] = float(s_ship_cost)
            meta['salesShippingPaid'] = bool(s_ship_cost > 0)
            meta['shippingPaid'] = bool(s_ship_cost > 0)
            meta['shippingStatus'] = 'paid' if s_ship_cost > 0 else 'pending'
            meta_changed = True
            _adjust_records(
                lambda e: any(k in (e.title or '') for k in ['পরিবহন', 'গাড়ি ভাড়া', 'ভাড়া']),
                lambda p: 'isShippingExpense' in (p.notes or '') or 'গাড়ি ভাড়া পরিশোধ' in (p.notes or ''),
                s_ship_cost,
            )
        elif s_ship_cost > s_ship_paid > Decimal('0.00') and is_s_ship_paid:
            meta['salesShippingPaid'] = False
            meta['shippingPaid'] = False
            meta['shippingStatus'] = 'partial'
            meta_changed = True

        # 2. Cement Loading
        c_bags = Decimal(str(meta.get('cementTotalBags') or 0))
        c_rate = Decimal(str(meta.get('cementLaborRate') or 0))
        c_raw = Decimal(str(meta.get('cementLaborCost') or meta.get('cementLoadingCharge') or 0))
        c_load_cost = c_raw if c_raw > 0 else (c_bags * c_rate if (c_bags > 0 and c_rate > 0) else Decimal('0.00'))
        c_load_paid = Decimal(str(meta.get('cementLoadingPaidAmount') if meta.get('cementLoadingPaidAmount') is not None else (c_load_cost if meta.get('cementLoadingPaid') else 0)))
        if c_load_paid > c_load_cost:
            meta['cementLoadingPaidAmount'] = float(c_load_cost)
            meta['cementLoadingPaid'] = bool(c_load_cost > 0)
            meta_changed = True
            _adjust_records(
                lambda e: 'লোডিং' in (e.title or '') and 'আনলোডিং' not in (e.title or '') and 'রড' not in (e.title or ''),
                lambda p: '"type":"loading"' in (p.notes or '').replace(' ', '') or 'সিমেন্ট লোডিং' in (p.notes or ''),
                c_load_cost,
            )
        elif c_load_cost > c_load_paid > Decimal('0.00') and meta.get('cementLoadingPaid'):
            meta['cementLoadingPaid'] = False
            meta_changed = True

        # 3. Rod Loading
        r_kg = Decimal(str(meta.get('rodRingTotalKg') or 0))
        r_rate = Decimal(str(meta.get('rodLaborRate') or 0))
        r_raw = Decimal(str(meta.get('rodLaborCost') if meta.get('rodLaborCost') is not None else (r_kg * r_rate if meta.get('chargeCalcMode') == 'rate' else (meta.get('laborCost') or 0))))
        r_load_cost = r_raw if r_raw > 0 else (r_kg * r_rate)
        r_load_paid = Decimal(str(meta.get('rodLaborPaidAmount') if meta.get('rodLaborPaidAmount') is not None else (r_load_cost if meta.get('rodLaborPaid') else 0)))
        if r_load_paid > r_load_cost:
            meta['rodLaborPaidAmount'] = float(r_load_cost)
            meta['rodLaborPaid'] = bool(r_load_cost > 0)
            meta_changed = True
            _adjust_records(
                lambda e: 'রড' in (e.title or '') and 'আনলোডিং' not in (e.title or ''),
                lambda p: '"type":"rod_loading"' in (p.notes or '').replace(' ', '') or 'রড লোডিং' in (p.notes or ''),
                r_load_cost,
            )
        elif r_load_cost > r_load_paid > Decimal('0.00') and meta.get('rodLaborPaid'):
            meta['rodLaborPaid'] = False
            meta_changed = True

        # 4. Cement Unloading
        cu_rate = Decimal(str(meta.get('cementUnloadingRate') or 0))
        cu_raw = Decimal(str(meta.get('cementUnloadingCost') if meta.get('cementUnloadingCost') is not None else (c_bags * cu_rate)))
        cu_cost = cu_raw if cu_raw > 0 else (c_bags * cu_rate)
        cu_paid = Decimal(str(meta.get('cementUnloadingPaidAmount') if meta.get('cementUnloadingPaidAmount') is not None else (cu_cost if meta.get('cementUnloadingPaid') else 0)))
        if cu_paid > cu_cost:
            meta['cementUnloadingPaidAmount'] = float(cu_cost)
            meta['cementUnloadingPaid'] = bool(cu_cost > 0)
            meta_changed = True
            _adjust_records(
                lambda e: 'আনলোডিং' in (e.title or '') and 'রড' not in (e.title or ''),
                lambda p: '"type":"cement_unloading"' in (p.notes or '').replace(' ', '') or 'সিমেন্ট আনলোডিং' in (p.notes or ''),
                cu_cost,
            )
        elif cu_cost > cu_paid > Decimal('0.00') and meta.get('cementUnloadingPaid'):
            meta['cementUnloadingPaid'] = False
            meta_changed = True

        # 5. Rod Unloading
        ru_rate = Decimal(str(meta.get('rodUnloadingRate') or 0))
        ru_raw = Decimal(str(meta.get('rodUnloadingCost') if meta.get('rodUnloadingCost') is not None else (r_kg * ru_rate)))
        ru_cost = ru_raw if ru_raw > 0 else (r_kg * ru_rate)
        ru_paid = Decimal(str(meta.get('rodUnloadingPaidAmount') if meta.get('rodUnloadingPaidAmount') is not None else (ru_cost if meta.get('rodUnloadingPaid') else 0)))
        if ru_paid > ru_cost:
            meta['rodUnloadingPaidAmount'] = float(ru_cost)
            meta['rodUnloadingPaid'] = bool(ru_cost > 0)
            meta_changed = True
            _adjust_records(
                lambda e: 'রড' in (e.title or '') and 'আনলোডিং' in (e.title or ''),
                lambda p: '"type":"rod_unloading"' in (p.notes or '').replace(' ', '') or 'রড আনলোডিং' in (p.notes or ''),
                ru_cost,
            )
        elif ru_cost > ru_paid > Decimal('0.00') and meta.get('rodUnloadingPaid'):
            meta['rodUnloadingPaid'] = False
            meta_changed = True

    return meta_changed


def _parse_tx_meta(notes_val):
    import json
    if notes_val and isinstance(notes_val, str) and notes_val.strip().startswith('{'):
        try:
            obj = json.loads(notes_val.split('\n')[0])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _snapshot_transaction(tx):
    meta = _parse_tx_meta(tx.notes)
    return {
        'invoice_no': tx.invoice_no or f'TX-{tx.id}',
        'transaction_type': 'order' if (meta.get('isOrder') and not meta.get('invoiced')) else tx.transaction_type,
        'party_name': tx.party_name or (tx.party.name if tx.party else ''),
        'site_name': tx.site_name or meta.get('siteName') or '',
        'engineer_name': meta.get('engineerName') or '',
        'subtotal': float(tx.subtotal or 0),
        'discount': float(tx.discount or 0),
        'shipping_cost': float(meta.get('shippingCost') or meta.get('transportCost') or 0),
        'labor_cost': float(meta.get('laborCost') or 0),
        'rod_labor_cost': float(meta.get('rodLaborCost') or 0),
        'rod_unloading_cost': float(meta.get('rodUnloadingCost') or 0),
        'cement_labor_cost': float(meta.get('cementLaborCost') or meta.get('cementLoadingCharge') or 0),
        'cement_unloading_cost': float(meta.get('cementUnloadingCost') or 0),
        'total_amount': float(tx.total_amount or 0),
        'paid_amount': float(tx.paid_amount or 0),
        'due_amount': float(tx.due_amount or 0),
        'payment_method': tx.payment_method or '',
        'status': tx.status or '',
        'user_note': meta.get('userNote') or '',
        'edit_reason': meta.get('editReason') or '',
        'items': [
            {
                'product_name': it.product_name or (it.product.name if it.product else ''),
                'quantity': float(it.quantity or 0),
                'price': float(it.price or 0),
                'unit': it.unit or '',
                'total': float(it.total or 0),
            }
            for it in tx.items.all().order_by('id')
        ],
    }


def _record_invoice_edit_log(instance, before_snap, request_user=None, explicit_reason=''):
    after_snap = _snapshot_transaction(instance)

    field_specs = [
        ('party_name', 'কাস্টমার / সাপ্লায়ার', 'str'),
        ('site_name', 'সাইট', 'str'),
        ('engineer_name', 'ইঞ্জিনিয়ার', 'str'),
        ('subtotal', 'পণ্যের মূল্য (Subtotal)', 'money'),
        ('discount', 'ছাড় (Discount)', 'money'),
        ('shipping_cost', 'গাড়ি ভাড়া', 'money'),
        ('labor_cost', 'লেবার খরচ', 'money'),
        ('rod_labor_cost', 'রড লোডিং লেবার', 'money'),
        ('rod_unloading_cost', 'রড আনলোডিং লেবার', 'money'),
        ('cement_labor_cost', 'সিমেন্ট লোডিং লেবার', 'money'),
        ('cement_unloading_cost', 'সিমেন্ট আনলোডিং লেবার', 'money'),
        ('total_amount', 'সর্বমোট বিল', 'money'),
        ('paid_amount', 'পরিশোধিত টাকা', 'money'),
        ('due_amount', 'বকেয়া', 'money'),
        ('payment_method', 'পেমেন্ট মাধ্যম', 'str'),
        ('status', 'স্ট্যাটাস', 'str'),
        ('user_note', 'মন্তব্য / নোট', 'str'),
    ]

    changes = []
    for key, label, kind in field_specs:
        old_v = before_snap.get(key)
        new_v = after_snap.get(key)
        if kind == 'money':
            if round(float(old_v or 0), 2) != round(float(new_v or 0), 2):
                changes.append({
                    'field': key,
                    'label': label,
                    'old_value': f'৳ {round(float(old_v or 0), 2):,.2f}',
                    'new_value': f'৳ {round(float(new_v or 0), 2):,.2f}',
                })
        else:
            o_str = str(old_v or '').strip()
            n_str = str(new_v or '').strip()
            if o_str != n_str:
                changes.append({
                    'field': key,
                    'label': label,
                    'old_value': o_str or '—',
                    'new_value': n_str or '—',
                })

    old_map = {}
    for it in before_snap.get('items', []):
        old_map.setdefault(it['product_name'], []).append(it)
    new_map = {}
    for it in after_snap.get('items', []):
        new_map.setdefault(it['product_name'], []).append(it)

    items_diff = []
    all_names = list(dict.fromkeys(list(old_map.keys()) + list(new_map.keys())))
    for pname in all_names:
        o_list = old_map.get(pname, [])
        n_list = new_map.get(pname, [])
        max_len = max(len(o_list), len(n_list))
        for idx in range(max_len):
            o_it = o_list[idx] if idx < len(o_list) else None
            n_it = n_list[idx] if idx < len(n_list) else None
            if o_it and not n_it:
                items_diff.append({
                    'action': 'removed',
                    'product_name': pname,
                    'unit': o_it['unit'],
                    'old_qty': o_it['quantity'],
                    'new_qty': 0,
                    'old_price': o_it['price'],
                    'new_price': 0,
                    'old_total': o_it['total'],
                    'new_total': 0,
                })
            elif n_it and not o_it:
                items_diff.append({
                    'action': 'added',
                    'product_name': pname,
                    'unit': n_it['unit'],
                    'old_qty': 0,
                    'new_qty': n_it['quantity'],
                    'old_price': 0,
                    'new_price': n_it['price'],
                    'old_total': 0,
                    'new_total': n_it['total'],
                })
            elif o_it and n_it:
                if (
                    round(o_it['quantity'], 2) != round(n_it['quantity'], 2)
                    or round(o_it['price'], 2) != round(n_it['price'], 2)
                    or round(o_it['total'], 2) != round(n_it['total'], 2)
                ):
                    items_diff.append({
                        'action': 'updated',
                        'product_name': pname,
                        'unit': n_it['unit'] or o_it['unit'],
                        'old_qty': o_it['quantity'],
                        'new_qty': n_it['quantity'],
                        'old_price': o_it['price'],
                        'new_price': n_it['price'],
                        'old_total': o_it['total'],
                        'new_total': n_it['total'],
                    })

    if not changes and not items_diff:
        return None

    summary_parts = [f"{c['label']}: {c['old_value']} ➔ {c['new_value']}" for c in changes[:3]]
    if items_diff:
        summary_parts.append(f"পণ্য তালিকা: {len(items_diff)}টি পরিবর্তন")
    summary_text = ' | '.join(summary_parts)

    reason_text = str(explicit_reason or after_snap.get('edit_reason') or '').strip()
    editor_name = ''
    editor_role = ''
    editor_user = None
    if request_user and getattr(request_user, 'is_authenticated', False):
        editor_user = request_user
        if hasattr(request_user, 'profile') and request_user.profile:
            editor_name = request_user.profile.full_name or request_user.username
            editor_role = request_user.profile.role
        else:
            editor_name = f"{request_user.first_name} {request_user.last_name}".strip() or request_user.username
            editor_role = 'developer' if request_user.is_superuser else 'admin'

    return InvoiceEditLog.objects.create(
        transaction=instance,
        invoice_no=after_snap['invoice_no'],
        transaction_type=after_snap['transaction_type'],
        edited_by=editor_user,
        edited_by_name=editor_name or 'সিস্টেম',
        edited_by_role=editor_role or 'admin',
        reason=reason_text,
        summary=summary_text,
        changes=changes,
        items_diff=items_diff,
    )


class InvoiceEditLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceEditLog
        fields = '__all__'


class TransactionSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)
    invoice_no = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    subtotal = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    discount = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    tax = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    total_amount = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    paid_amount = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    due_amount = RoundedDecimalField(max_digits=12, decimal_places=2, required=False)
    items = TransactionItemSerializer(many=True, required=False)

    class Meta:
        model = Transaction
        fields = '__all__'

    def validate(self, attrs):
        tx_type = attrs.get('transaction_type') or (self.instance.transaction_type if self.instance else None)
        paid_amt = attrs.get('paid_amount')
        if paid_amt is None and self.instance:
            paid_amt = self.instance.paid_amount
        paid_amt = Decimal(str(paid_amt or 0))

        pay_method = (attrs.get('payment_method') or (self.instance.payment_method if self.instance else 'cash') or 'cash').lower()
        if 'payment_method' in attrs:
            attrs['payment_method'] = pay_method
        curr_status = attrs.get('status') or (self.instance.status if self.instance else 'pending')

        # Enforce balance check on money outflows (purchase, payment_out, or sale_return) only when active/approved
        if tx_type in ['purchase', 'payment_out', 'sale_return'] and curr_status not in ['pending', 'draft', 'cancelled', 'rejected']:
            import json
            notes_val = attrs.get('notes') if 'notes' in attrs else (self.instance.notes if self.instance else '')
            meta = {}
            if notes_val and notes_val.strip().startswith('{'):
                try:
                    meta = json.loads(notes_val.split('\n')[0])
                except Exception:
                    meta = {}

            pm_name_l = str(meta.get('paymentMethodName') or '').strip().lower()
            is_bank_payment = 'bank' in pay_method or 'bank' in pm_name_l or 'bank_to_bank' in str(meta).lower()
            is_cheque = any(c in pay_method for c in ['cheque', 'check']) or pm_name_l in ('cheque', 'check')

            ship_payer = meta.get('shippingPayer', 'shop')
            labor_payer = meta.get('laborPayer', 'shop')
            ship_paid = Decimal(str(meta.get('shippingPaidAmount') or (meta.get('shippingCost') if meta.get('shippingStatus') == 'paid' else 0) or 0)) if ship_payer != 'supplier' else Decimal('0.00')
            lab_paid = Decimal(str(meta.get('laborPaidAmount') or (meta.get('laborCost') if meta.get('laborStatus') == 'paid' else 0) or 0)) if labor_payer != 'supplier' else Decimal('0.00')
            extra_cash_expenses = ship_paid + lab_paid

            # Compute how much cash was ALREADY deducted by this existing active transaction
            old_cash_out = Decimal('0.00')
            if self.instance and self.instance.status not in ['pending', 'draft', 'cancelled', 'rejected']:
                old_meta = {}
                if self.instance.notes and self.instance.notes.strip().startswith('{'):
                    try:
                        old_meta = json.loads(self.instance.notes.split('\n')[0])
                    except Exception:
                        old_meta = {}
                old_pm = (self.instance.payment_method or 'cash').lower()
                old_pm_name_l = str(old_meta.get('paymentMethodName') or '').strip().lower()
                old_is_bank = (
                    'bank' in old_pm
                    or 'bank' in old_pm_name_l
                    or 'bank_to_bank' in str(old_meta).lower()
                    or any(c in old_pm for c in ['cheque', 'check'])
                    or old_pm_name_l in ('cheque', 'check')
                )
                old_paid_val = Decimal(str(self.instance.paid_amount or 0))
                old_s_payer = old_meta.get('shippingPayer', 'shop')
                old_l_payer = old_meta.get('laborPayer', 'shop')
                old_s_paid = Decimal(str(old_meta.get('shippingPaidAmount') or (old_meta.get('shippingCost') if old_meta.get('shippingStatus') == 'paid' else 0) or 0)) if old_s_payer != 'supplier' else Decimal('0.00')
                old_l_paid = Decimal(str(old_meta.get('laborPaidAmount') or (old_meta.get('laborCost') if old_meta.get('laborStatus') == 'paid' else 0) or 0)) if old_l_payer != 'supplier' else Decimal('0.00')
                if old_is_bank:
                    old_cash_out = old_s_paid + old_l_paid
                else:
                    old_cash_out = old_paid_val + old_s_paid + old_l_paid

            # Current available balances (already reflects any active existing transactions & drawer Expenses)
            curr_cash_bal, curr_bank_bal = get_available_balances()

            if is_bank_payment or is_cheque:
                target_bank = attrs.get('bank_account') or (self.instance.bank_account if self.instance else None)
                bank_id = meta.get('bankId') or meta.get('bank_id')
                bank_name = meta.get('selectedShopBank') or meta.get('bankName') or meta.get('chequeBank')
                if not target_bank and bank_id and str(bank_id).isdigit():
                    target_bank = Bank.objects.filter(id=int(bank_id)).first()
                elif not target_bank and bank_name:
                    clean_bn = str(bank_name).split(' - ')[0].split(' (')[0].strip()
                    target_bank = Bank.objects.filter(name__icontains=clean_bn).first()

                live_banks = get_banks_live_summary(exclude_tx_id=exclude_id)
                avail_balance = live_banks[target_bank.id]['current_balance'] if (target_bank and target_bank.id in live_banks) else (target_bank.balance if target_bank else curr_bank_bal)
                bank_label = f"'{target_bank.name}'" if target_bank else "ব্যাংক"
                if paid_amt > Decimal('0.00') and paid_amt > avail_balance:
                    raise serializers.ValidationError({
                        'paid_amount': f"পর্যাপ্ত ব্যাংক ব্যালেন্স নেই! (নির্বাচিত {bank_label} একাউন্ট ব্যালেন্স: ৳ {avail_balance:,.2f}, পেমেন্ট দিতে চাচ্ছেন: ৳ {paid_amt:,.2f})। অনুগ্রহ করে আগে এই ব্যাংক একাউন্টে ব্যালেন্স জমা করুন অথবা বাকি চালান হিসেবে কাটুন।"
                    })

                net_cash_needed = extra_cash_expenses - old_cash_out
                if net_cash_needed > Decimal('0.00') and net_cash_needed > curr_cash_bal:
                    raise serializers.ValidationError({
                        'paid_amount': f"পর্যাপ্ত নগদ ক্যাশ ব্যালেন্স নেই! (বর্তমান ক্যাশ ব্যালেন্স: ৳ {curr_cash_bal:,.2f}, গাড়ি ভাড়া ও লেবার বাবদ অতিরিক্ত নগদ পরিশোধ করতে চাচ্ছেন: ৳ {net_cash_needed:,.2f})। ক্যাশে পর্যাপ্ত ব্যালেন্স না থাকলে গাড়ি ভাড়া/লেবার নগদ পরিশোধ করা যাবে না।"
                    })
            else:
                total_cash_needed = paid_amt + extra_cash_expenses
                net_cash_needed = total_cash_needed - old_cash_out
                if net_cash_needed > Decimal('0.00') and net_cash_needed > curr_cash_bal:
                    breakdown = f"পণ্য বাবদ: ৳ {paid_amt:,.2f}"
                    if ship_paid > 0:
                        breakdown += f" + গাড়ি ভাড়া: ৳ {ship_paid:,.2f}"
                    if lab_paid > 0:
                        breakdown += f" + লেবার খরচ: ৳ {lab_paid:,.2f}"
                    raise serializers.ValidationError({
                        'paid_amount': f"পর্যাপ্ত নগদ ক্যাশ ব্যালেন্স নেই! (বর্তমান ক্যাশ ব্যালেন্স: ৳ {curr_cash_bal:,.2f}, অতিরিক্ত নগদ পরিশোধ করতে চাচ্ছেন: ৳ {net_cash_needed:,.2f} [{breakdown}])। ক্যাশে পর্যাপ্ত ব্যালেন্স না থাকলে নগদ প্রদান বা গাড়ি ভাড়া/লেবার পরিশোধ করা যাবে না।"
                    })

        return attrs

    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        if not validated_data.get('invoice_no'):
            from django.utils import timezone
            year = timezone.now().year
            last_id = Transaction.objects.order_by('-id').first()
            next_id = (last_id.id + 1) if last_id else 1
            validated_data['invoice_no'] = f"INV-{year}-{next_id:04d}"

        party = validated_data.get('party')
        if party and not validated_data.get('party_name'):
            validated_data['party_name'] = party.name
            validated_data['party_phone'] = party.phone

        transaction = Transaction.objects.create(**validated_data)
        is_active = transaction.status not in ['pending', 'draft', 'cancelled', 'rejected']

        affected_product_ids = set()

        for item_data in items_data:
            sell_price_input = item_data.pop('sell_price', None)
            item_data.pop('cost_price', None)

            t_item = TransactionItem.objects.create(transaction=transaction, **item_data)
            prod = t_item.product
            if not prod and t_item.product_name:
                prod = Product.objects.filter(name__iexact=t_item.product_name.strip()).first()
                if not prod and is_active:
                    prod = find_or_create_product_for_purchase(
                        item_name=t_item.product_name,
                        unit=t_item.unit,
                        price=t_item.price,
                        sell_price=sell_price_input
                    )
                if prod:
                    t_item.product = prod
                    t_item.save(update_fields=['product'])

            if prod and is_active:
                affected_product_ids.add(prod.id)
                # Update selling price if specified in purchase
                if transaction.transaction_type == 'purchase' and sell_price_input is not None and float(sell_price_input) > 0:
                    prod.sell_price = round(float(sell_price_input), 2)
                    prod.save(update_fields=['sell_price'])

        if party and is_active:
            recalculate_party_balances(party)

        # Trigger engineer balance recalculation if tagged in notes
        if is_active and transaction.notes and transaction.notes.strip().startswith('{'):
            try:
                import json
                meta_val = json.loads(transaction.notes.split('\n')[0])
                eng_id_val = meta_val.get('engineerId') or meta_val.get('selectedEngineerId')
                if eng_id_val:
                    eng_obj = Party.objects.filter(id=int(eng_id_val), party_type='engineer').first()
                    if eng_obj:
                        recalculate_party_balances(eng_obj)
            except Exception:
                pass

        # Chronologically recalculate stock & weighted cost for all affected products
        if is_active:
            for pid in affected_product_ids:
                recalculate_product_stock_and_cost(pid)

        return transaction

    def update(self, instance, validated_data):
        import json
        items_data = validated_data.pop('items', None)
        before_snap = _snapshot_transaction(instance)
        old_party_id = instance.party_id
        old_party = Party.objects.filter(id=old_party_id).first() if old_party_id else None
        old_notes = instance.notes or ''

        affected_product_ids = set(instance.items.exclude(product__isnull=True).values_list('product_id', flat=True))
        for unlinked_it in instance.items.filter(product__isnull=True):
            if unlinked_it.product_name:
                matched_old_p = Product.objects.filter(name__iexact=unlinked_it.product_name.strip()).first()
                if matched_old_p:
                    affected_product_ids.add(matched_old_p.id)

        old_is_active = instance.status not in ['pending', 'draft', 'cancelled', 'rejected']

        # 1. Delete old items if new items provided
        if items_data is not None:
            instance.items.all().delete()

        # 2. Update instance attributes
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        # 2b. Sync party_name, party_phone, and customer_site whenever party is present or changed
        if instance.party_id:
            curr_party = instance.party or Party.objects.filter(id=instance.party_id).first()
            if curr_party:
                if instance.party_id != old_party_id or 'party_name' not in validated_data or not instance.party_name:
                    instance.party_name = curr_party.name
                if instance.party_id != old_party_id or 'party_phone' not in validated_data or not instance.party_phone:
                    instance.party_phone = curr_party.phone

                # Prevent stale customer_site belonging to a different customer
                if instance.customer_site_id and instance.customer_site and instance.customer_site.customer_id != curr_party.id:
                    if instance.site_name and instance.site_name.strip():
                        new_site, _ = CustomerSite.objects.get_or_create(
                            customer=curr_party,
                            name=instance.site_name.strip(),
                            defaults={
                                'address': instance.site_address or instance.site_name.strip(),
                                'contact_phone': instance.site_contact or '',
                            },
                        )
                        instance.customer_site = new_site
                    else:
                        instance.customer_site = None

        # 2c. Sync notes metadata (party info, accurate historical previousBalance, and drawer Expense sync)
        if instance.notes and instance.notes.strip().startswith('{'):
            try:
                note_lines = instance.notes.split('\n')
                meta_obj = json.loads(note_lines[0])
                if isinstance(meta_obj, dict):
                    meta_dirty = False
                    if instance.party_id:
                        curr_p = instance.party or Party.objects.filter(id=instance.party_id).first()
                        if curr_p:
                            if 'partyId' in meta_obj and str(meta_obj.get('partyId')) != str(curr_p.id):
                                meta_obj['partyId'] = str(curr_p.id)
                                meta_dirty = True
                            if 'partyName' in meta_obj and meta_obj.get('partyName') != curr_p.name:
                                meta_obj['partyName'] = curr_p.name
                                meta_dirty = True
                            if 'partyPhone' in meta_obj and meta_obj.get('partyPhone') != (curr_p.phone or ''):
                                meta_obj['partyPhone'] = curr_p.phone or ''
                                meta_dirty = True
                            if 'partyAddress' in meta_obj and meta_obj.get('partyAddress') != (curr_p.address or ''):
                                meta_obj['partyAddress'] = curr_p.address or ''
                                meta_dirty = True
                            if 'businessName' in meta_obj and meta_obj.get('businessName') != (curr_p.business_name or curr_p.name):
                                meta_obj['businessName'] = curr_p.business_name or curr_p.name
                                meta_dirty = True

                            # Always compute exact historical previous balance prior to this invoice's timestamp
                            # when full invoice edit occurs (items_data provided or party changed)
                            if items_data is not None or instance.party_id != old_party_id or instance.transaction_type in ['payment_in', 'payment_out']:
                                hist_bal = calculate_historical_party_balance_before_tx(curr_p, instance)
                                hist_bal_float = round(float(hist_bal), 2)
                                if instance.transaction_type == 'purchase':
                                    if meta_obj.get('previousSupplierDue') != hist_bal_float:
                                        meta_obj['previousSupplierDue'] = hist_bal_float
                                        meta_dirty = True
                                elif instance.transaction_type in ['sale', 'payment_in', 'payment_out']:
                                    if meta_obj.get('previousBalance') != hist_bal_float:
                                        meta_obj['previousBalance'] = hist_bal_float
                                        meta_dirty = True

                    # Auto-sync paid drawer Expense & payment_out records when invoice charges are edited
                    if items_data is not None or instance.party_id != old_party_id:
                        if sync_linked_drawer_records_on_invoice_edit(instance, meta_obj):
                            meta_dirty = True

                    if meta_dirty:
                        note_lines[0] = json.dumps(meta_obj, ensure_ascii=False)
                        instance.notes = '\n'.join(note_lines)
            except Exception:
                pass

        instance.save()

        new_is_active = instance.status not in ['pending', 'draft', 'cancelled', 'rejected']

        # 3. If items are provided, create new items
        if items_data is not None:
            for item_data in items_data:
                sell_price_input = item_data.pop('sell_price', None)
                item_data.pop('cost_price', None)
                t_item = TransactionItem.objects.create(transaction=instance, **item_data)
                prod = t_item.product

                if not prod and t_item.product_name:
                    prod = Product.objects.filter(name__iexact=t_item.product_name.strip()).first()
                    if not prod and new_is_active:
                        prod = find_or_create_product_for_purchase(
                            item_name=t_item.product_name,
                            unit=t_item.unit,
                            price=t_item.price,
                            sell_price=sell_price_input
                        )
                    if prod:
                        t_item.product = prod
                        t_item.save(update_fields=['product'])

                if prod and (old_is_active or new_is_active):
                    affected_product_ids.add(prod.id)
                    if new_is_active and instance.transaction_type == 'purchase' and sell_price_input is not None and float(sell_price_input) > 0:
                        prod.sell_price = round(float(sell_price_input), 2)
                        prod.save(update_fields=['sell_price'])

        # 4. When transitioning from unapproved (pending/draft) to active (approved),
        # ensure any unlinked items now create/find products and get added to affected_product_ids
        if not old_is_active and new_is_active:
            for it in instance.items.all():
                p = it.product
                if not p and it.product_name:
                    p = Product.objects.filter(name__iexact=it.product_name.strip()).first()
                    if not p:
                        p = find_or_create_product_for_purchase(
                            item_name=it.product_name,
                            unit=it.unit,
                            price=it.price
                        )
                    if p:
                        it.product = p
                        it.save(update_fields=['product'])
                if p:
                    affected_product_ids.add(p.id)

        # 5. Recalculate party balances for old and new party + BOTH old and new engineers
        if old_is_active or new_is_active:
            if old_party:
                recalculate_party_balances(old_party)
            if instance.party_id and (not old_party or instance.party_id != old_party.id):
                new_party = Party.objects.filter(id=instance.party_id).first()
                if new_party:
                    recalculate_party_balances(new_party)

            # Trigger engineer balance recalculation for BOTH previous and new engineers
            affected_engineer_ids = set()
            for n_source in [old_notes, instance.notes]:
                if n_source and n_source.strip().startswith('{'):
                    try:
                        meta_val = json.loads(n_source.split('\n')[0])
                        eng_id_val = meta_val.get('engineerId') or meta_val.get('selectedEngineerId')
                        if eng_id_val and str(eng_id_val).isdigit():
                            affected_engineer_ids.add(int(eng_id_val))
                    except Exception:
                        pass
            for eid in affected_engineer_ids:
                eng_obj = Party.objects.filter(id=eid, party_type='engineer').first()
                if eng_obj:
                    recalculate_party_balances(eng_obj)

        # 6. Chronologically recalculate stock & weighted cost for all affected products
        if old_is_active or new_is_active:
            for pid in affected_product_ids:
                recalculate_product_stock_and_cost(pid)

        # 7. Record detailed Edit Log (who, when, why, and field/item diffs)
        req = self.context.get('request') if hasattr(self, 'context') and isinstance(self.context, dict) else None
        req_user = getattr(req, 'user', None) if req else None
        explicit_reason = ''
        if hasattr(self, 'initial_data') and isinstance(self.initial_data, dict):
            explicit_reason = self.initial_data.get('edit_reason', '') or ''
        _record_invoice_edit_log(instance, before_snap, request_user=req_user, explicit_reason=explicit_reason)

        return instance

class ExpenseCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = '__all__'

class ExpenseSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)

    class Meta:
        model = Expense
        fields = '__all__'

    def validate(self, attrs):
        cat_name = attrs.get('category_name') or (self.instance.category_name if self.instance else '')
        if not attrs.get('title'):
            attrs['title'] = cat_name or 'সাধারণ খরচ'

        amt = attrs.get('amount')
        if amt is None and self.instance:
            amt = self.instance.amount
        amt = Decimal(str(amt or 0))

        pay_method = (attrs.get('payment_method') or (self.instance.payment_method if self.instance else 'cash') or 'cash').lower()

        if amt > 0:
            is_adjustment = (
                any(k in pay_method for k in ['adjust', 'সমন্বয়', 'due']) or
                'সমন্বয়' in cat_name or
                'আয়' in cat_name or
                'কমিশন আয়' in cat_name
            )
            if not is_adjustment:
                exclude_id = self.instance.id if self.instance else None
                cash_bal, bank_bal = get_available_balances(exclude_expense_id=exclude_id)
                is_bank = any(b in pay_method for b in ['bank', 'cheque', 'mobile', 'bkash'])
                if is_bank:
                    target_bank = attrs.get('bank_account') or (self.instance.bank_account if self.instance else None)
                    if target_bank:
                        live_banks = get_banks_live_summary(exclude_expense_id=exclude_id)
                        target_bank_bal = live_banks[target_bank.id]['current_balance'] if target_bank.id in live_banks else target_bank.balance
                        if amt > target_bank_bal:
                            raise serializers.ValidationError({
                                'amount': f"পর্যাপ্ত ব্যাংক ব্যালেন্স নেই! (নির্বাচিত '{target_bank.name}' একাউন্ট ব্যালেন্স: ৳ {target_bank_bal:,.2f}, খরচ দিতে চাচ্ছেন: ৳ {amt:,.2f})। অনুগ্রহ করে আগে এই ব্যাংক একাউন্টে ব্যালেন্স জমা করুন।"
                            })
                    elif amt > bank_bal:
                        raise serializers.ValidationError({
                            'amount': f"পর্যাপ্ত ব্যাংক ব্যালেন্স নেই! (বর্তমান ব্যাংক ব্যালেন্স: ৳ {bank_bal:,.2f}, খরচ দিতে চাচ্ছেন: ৳ {amt:,.2f})। অনুগ্রহ করে আগে ব্যাংকে ব্যালেন্স জমা করুন।"
                        })
                else:
                    if amt > cash_bal:
                        raise serializers.ValidationError({
                            'amount': f"পর্যাপ্ত নগদ ক্যাশ ব্যালেন্স নেই! (বর্তমান ক্যাশ ব্যালেন্স: ৳ {cash_bal:,.2f}, খরচ দিতে চাচ্ছেন: ৳ {amt:,.2f})। অনুগ্রহ করে আগে ক্যাশে ব্যালেন্স জমা করুন।"
                        })
        return attrs

    def create(self, validated_data):
        cat_name = validated_data.get('category_name')
        if cat_name and not validated_data.get('category'):
            cat, _ = ExpenseCategory.objects.get_or_create(name=cat_name.strip())
            validated_data['category'] = cat
        if not validated_data.get('title') and cat_name:
            validated_data['title'] = cat_name
        return super().create(validated_data)

    def update(self, instance, validated_data):
        cat_name = validated_data.get('category_name')
        if cat_name and not validated_data.get('category'):
            cat, _ = ExpenseCategory.objects.get_or_create(name=cat_name.strip())
            validated_data['category'] = cat
        if not validated_data.get('title') and cat_name:
            validated_data['title'] = cat_name
        return super().update(instance, validated_data)

class HawlatSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(read_only=True)

    class Meta:
        model = Hawlat
        fields = '__all__'


from django.contrib.auth.models import User
from .models import UserProfile

class UserProfileSerializer(serializers.ModelSerializer):
    role_display = serializers.CharField(source='get_role_display', read_only=True)
    role_badge = serializers.CharField(source='role_display_badge', read_only=True)

    class Meta:
        model = UserProfile
        fields = ['id', 'role', 'role_display', 'role_badge', 'full_name', 'phone', 'avatar', 'is_active', 'created_at']


class UserSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    role = serializers.SerializerMethodField()
    role_display = serializers.SerializerMethodField()
    role_badge = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name', 'is_active', 'is_superuser', 'profile', 'role', 'role_display', 'role_badge', 'full_name', 'phone', 'avatar', 'date_joined']

    def get_role(self, obj):
        if hasattr(obj, 'profile') and obj.profile and obj.profile.role:
            return 'viewer' if obj.profile.role == 'staff' else obj.profile.role
        if obj.is_superuser:
            return 'developer'
        return 'viewer'

    def get_role_display(self, obj):
        if hasattr(obj, 'profile') and obj.profile:
            return obj.profile.get_role_display()
        return 'ডেভেলপার' if obj.is_superuser else 'ভিউয়ার'

    def get_role_badge(self, obj):
        if hasattr(obj, 'profile') and obj.profile:
            return obj.profile.role_display_badge
        return '🛠️ ডেভেলপার' if obj.is_superuser else '👁️ ভিউয়ার'

    def get_full_name(self, obj):
        if hasattr(obj, 'profile') and obj.profile and obj.profile.full_name:
            return obj.profile.full_name
        name = f"{obj.first_name} {obj.last_name}".strip()
        return name or obj.username

    def get_phone(self, obj):
        if hasattr(obj, 'profile') and obj.profile:
            return obj.profile.phone or ''
        return ''

    def get_avatar(self, obj):
        if hasattr(obj, 'profile') and obj.profile:
            return obj.profile.avatar or ''
        return ''


