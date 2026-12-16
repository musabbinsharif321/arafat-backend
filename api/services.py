from decimal import Decimal
import json
from .models import Product, TransactionItem

def recalculate_product_stock_and_cost(product_or_id):
    """
    Chronologically recalculates stock and weighted average purchase price
    for a given product from all its historical transactions.
    """
    if not product_or_id:
        return None
    
    if isinstance(product_or_id, (int, str)):
        try:
            product = Product.objects.get(id=int(product_or_id))
        except (Product.DoesNotExist, ValueError):
            return None
    else:
        product = product_or_id

    # Lock initial opening_purchase_price once if opening_stock exists so repeated edits never drift cost
    raw_open_price = product.opening_purchase_price
    has_open_price = raw_open_price is not None and float(raw_open_price) > 0
    initial_open_price = float(raw_open_price) if has_open_price else (
        float(product.purchase_price or 0.0) if float(product.opening_stock or 0.0) > 0 else 0.0
    )
    if float(product.opening_stock or 0.0) > 0 and not has_open_price and initial_open_price > 0:
        product.opening_purchase_price = Decimal(str(round(initial_open_price, 2)))
        product.save(update_fields=['opening_purchase_price'])

    items = (
        TransactionItem.objects
        .filter(product=product)
        .select_related('transaction')
        .prefetch_related('transaction__items')
        .order_by('transaction__created_at', 'transaction__id', 'id')
    )

    if not items.exists():
        product.stock = product.opening_stock or Decimal('0.00')
        update_cols = ['stock']
        if initial_open_price > 0:
            product.purchase_price = Decimal(str(round(initial_open_price, 2)))
            update_cols.append('purchase_price')
        product.save(update_fields=update_cols)
        return product

    running_stock = float(product.opening_stock or 0.0)
    running_purchase_price = initial_open_price

    for item in items:
        tx = item.transaction
        if not tx:
            continue
        if tx.status in ['pending', 'draft', 'cancelled', 'rejected']:
            continue
        
        tx_type = tx.transaction_type
        qty = float(item.quantity or 0)
        unit_price = float(item.price or 0)

        if tx_type == 'purchase':
            # Extract landed cost (shipping + labor from notes)
            extra_per_unit = 0.0
            if tx.notes and tx.notes.strip().startswith('{'):
                try:
                    first_line = tx.notes.split('\n')[0]
                    meta = json.loads(first_line)
                    is_landed_auto = meta.get('isLandedCostAuto', True)
                    if is_landed_auto is not False and is_landed_auto != 'false' and is_landed_auto != 0:
                        ship = float(meta.get('shippingCost') or 0.0)
                        lab = float(meta.get('laborCost') or 0.0)
                        tot_extra = ship + lab
                        tot_qty = sum(float(it.quantity or 0) for it in tx.items.all())
                        if tot_qty > 0 and tot_extra > 0:
                            extra_per_unit = tot_extra / tot_qty
                except Exception:
                    pass

            landed_price = unit_price + extra_per_unit

            if (running_stock + qty) > 0 and running_stock > 0 and running_purchase_price > 0:
                running_purchase_price = ((running_stock * running_purchase_price) + (qty * landed_price)) / (running_stock + qty)
            elif landed_price > 0:
                running_purchase_price = landed_price

            running_stock += qty

        elif tx_type == 'sale':
            running_stock = max(0.0, running_stock - qty)

        elif tx_type == 'sale_return':
            running_stock += qty

        elif tx_type == 'purchase_return':
            running_stock = max(0.0, running_stock - qty)

    product.stock = Decimal(str(round(running_stock, 2)))
    if running_purchase_price > 0:
        product.purchase_price = Decimal(str(round(running_purchase_price, 2)))
    product.save(update_fields=['stock', 'purchase_price'])
    return product


def generate_product_cost_log(product_or_id):
    """
    Generates a full chronological step-by-step history log for a product,
    showing every invoice, quantity change, rate, and weighted cost calculation formula.
    """
    if not product_or_id:
        return None
    
    if isinstance(product_or_id, (int, str)):
        try:
            product = Product.objects.get(id=int(product_or_id))
        except (Product.DoesNotExist, ValueError):
            return None
    else:
        product = product_or_id

    raw_open_price = product.opening_purchase_price
    has_open_price = raw_open_price is not None and float(raw_open_price) > 0
    initial_open_price = float(raw_open_price) if has_open_price else (
        float(product.purchase_price or 0.0) if float(product.opening_stock or 0.0) > 0 else 0.0
    )

    items = (
        TransactionItem.objects
        .filter(product=product)
        .select_related('transaction', 'transaction__party')
        .prefetch_related('transaction__items')
        .order_by('transaction__created_at', 'transaction__id', 'id')
    )

    items_list = list(items)
    logs = []
    running_stock = float(product.opening_stock or 0.0)
    running_purchase_price = initial_open_price
    any_prior_edited = False

    if product.opening_stock and float(product.opening_stock) > 0:
        logs.append({
            'invoice_no': 'OPENING-STOCK',
            'date': product.created_at.strftime('%Y-%m-%d') if product.created_at else '',
            'type': 'opening_stock',
            'type_bn': 'প্রারম্ভিক মজুদ (Opening Stock)',
            'party_name': 'দোকান মজুদ',
            'quantity': float(product.opening_stock),
            'unit': product.unit,
            'unit_price': round(initial_open_price, 2),
            'landed_price': round(initial_open_price, 2),
            'extra_cost_per_unit': 0.0,
            'stock_before': 0.0,
            'stock_after': float(product.opening_stock),
            'cost_before': 0.0,
            'cost_after': round(initial_open_price, 2),
            'formula': f"প্রারম্ভিক মজুদ: {float(product.opening_stock)} {product.unit}",
            'is_edited': False,
            'edited_at': '',
        })

    for idx, item in enumerate(items_list):
        tx = item.transaction
        if not tx:
            continue
        if tx.status in ['pending', 'draft', 'cancelled', 'rejected']:
            continue
        
        tx_type = tx.transaction_type
        qty = float(item.quantity or 0)
        unit_price = float(item.price or 0)
        stock_before = running_stock
        cost_before = running_purchase_price

        formula = ""
        extra_per_unit = 0.0

        if tx_type == 'purchase':
            if tx.notes and tx.notes.strip().startswith('{'):
                try:
                    first_line = tx.notes.split('\n')[0]
                    meta = json.loads(first_line)
                    is_landed_auto = meta.get('isLandedCostAuto', True)
                    if is_landed_auto is not False and is_landed_auto != 'false' and is_landed_auto != 0:
                        ship = float(meta.get('shippingCost') or 0.0)
                        lab = float(meta.get('laborCost') or 0.0)
                        tot_extra = ship + lab
                        tot_qty = sum(float(it.quantity or 0) for it in tx.items.all())
                        if tot_qty > 0 and tot_extra > 0:
                            extra_per_unit = tot_extra / tot_qty
                except Exception:
                    pass

            landed_price = unit_price + extra_per_unit

            if (running_stock + qty) > 0 and running_stock > 0 and running_purchase_price > 0:
                new_price = ((running_stock * running_purchase_price) + (qty * landed_price)) / (running_stock + qty)
                formula = f"(({round(running_stock, 2)} × ৳{round(running_purchase_price, 2)}) + ({round(qty, 2)} × ৳{round(landed_price, 2)})) / {round(running_stock + qty, 2)} = ৳{round(new_price, 2)}"
                running_purchase_price = new_price
            elif landed_price > 0:
                running_purchase_price = landed_price
                formula = f"নতুন রেট: ৳{round(landed_price, 2)}"

            running_stock += qty

        elif tx_type == 'sale':
            running_stock = max(0.0, running_stock - qty)
            formula = f"বিক্রি: -{round(qty, 2)} {product.unit} (ক্রয়মূল্য অপরিবর্তিত ৳{round(running_purchase_price, 2)})"

        elif tx_type == 'sale_return':
            running_stock += qty
            formula = f"বিক্রয় ফেরত: +{round(qty, 2)} {product.unit} (ক্রয়মূল্য ৳{round(running_purchase_price, 2)})"

        elif tx_type == 'purchase_return':
            running_stock = max(0.0, running_stock - qty)
            formula = f"ক্রয় ফেরত: -{round(qty, 2)} {product.unit} (ক্রয়মূল্য ৳{round(running_purchase_price, 2)})"

        party_name = tx.party_name or (tx.party.name if tx.party else '')
        
        type_labels = {
            'purchase': 'ক্রয় (Purchase)',
            'sale': 'বিক্রয় (Sale)',
            'sale_return': 'বিক্রয় ফেরত (Sale Return)',
            'purchase_return': 'ক্রয় ফেরত (Purchase Return)',
            'payment_in': 'পেমেন্ট গ্রহণ',
            'payment_out': 'পেমেন্ট প্রদান',
            'loan_in': 'লোন গ্রহণ'
        }

        # Check if transaction was edited/updated after its creation
        is_edited = False
        edit_date_str = ""
        subsequent_purchases_count = 0
        subsequent_total_count = 0
        recalc_reason = ""

        if tx.updated_at and tx.created_at:
            time_diff = (tx.updated_at - tx.created_at).total_seconds()
            if time_diff > 10:  # edited more than 10s after initial creation
                is_edited = True
                any_prior_edited = True
                edit_date_str = tx.updated_at.strftime('%d/%m/%Y %I:%M %p')
                subsequent_items = items_list[idx + 1:]
                subsequent_purchases_count = sum(1 for it in subsequent_items if it.transaction and it.transaction.transaction_type == 'purchase')
                subsequent_total_count = len(subsequent_items)
                recalc_reason = "চালানটিতে পণ্য বা পরিমাণ সংশোধন করায় পূর্ববর্তী স্টক পরিবর্তিত হয়েছিল।"

        logs.append({
            'transaction_id': tx.id,
            'invoice_no': tx.invoice_no,
            'date': tx.created_at.strftime('%d/%m/%Y %I:%M %p') if tx.created_at else '',
            'raw_date': tx.created_at.isoformat() if tx.created_at else '',
            'is_edited': is_edited,
            'edited_at': edit_date_str,
            'recalculation_reason': recalc_reason,
            'subsequent_purchases_recalculated': subsequent_purchases_count,
            'subsequent_transactions_recalculated': subsequent_total_count,
            'was_recomputed_due_to_prior_edit': (not is_edited) and any_prior_edited,
            'transaction_type': tx_type,
            'transaction_type_label': type_labels.get(tx_type, tx_type),
            'party_name': party_name,
            'quantity': qty,
            'unit': product.unit,
            'rate': unit_price,
            'extra_per_unit': round(extra_per_unit, 2),
            'landed_cost': round(unit_price + extra_per_unit, 2),
            'stock_before': round(stock_before, 2),
            'stock_after': round(running_stock, 2),
            'cost_before': round(cost_before, 2),
            'cost_after': round(running_purchase_price, 2),
            'cost_change': round(running_purchase_price - cost_before, 2),
            'formula': formula
        })

    has_recalculations = any(l.get('is_edited', False) for l in logs)
    latest_recalc_date = max([l.get('edited_at', '') for l in logs if l.get('is_edited', False)], default="")

    return {
        'product_id': product.id,
        'product_name': product.name,
        'unit': product.unit,
        'current_stock': float(product.stock),
        'current_purchase_price': float(product.purchase_price),
        'has_recalculations': has_recalculations,
        'latest_recalculation_date': latest_recalc_date,
        'logs': logs[::-1]  # Latest first
    }
