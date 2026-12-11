"""Reliable paid-table analytics in India time.

Collections use actual paid visit totals. Dish/category values use saved line
prices before bill-level discounts/refunds because a refund cannot be safely
attributed to one dish. Bulk orders are intentionally excluded.
"""
import calendar
import json
import re
from datetime import date, datetime, time as day_time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def _value(params, key, default=''):
    value = (params or {}).get(key, [default])
    return value[0] if isinstance(value, list) else value


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Use a valid date in YYYY-MM-DD format')
    try:
        result = date.fromisoformat(value)
    except ValueError:
        raise ValueError('Choose valid calendar dates')
    if not 2000 <= result.year <= 2100:
        raise ValueError('Choose dates from 2000 to 2100')
    return result


def _month_shift(first, offset):
    number = first.year * 12 + first.month - 1 + offset
    return date(number // 12, number % 12 + 1, 1)


def _bound(day):
    return datetime.combine(day, day_time(), IST).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _pct(current, previous):
    return round((current - previous) / previous * 100, 1) if previous else None


def _ranking(rows):
    def ranked(key):
        return sorted(rows, key=lambda row: (-row[key], -row['gross_paise'], -row['quantity'], row['item_id']))[:5]
    return {'top_items_quantity': ranked('quantity'), 'top_items_value': ranked('gross_paise'),
            'items_sold': sum(row['quantity'] for row in rows)}


def sales_snapshot(db, now=None, params=None):
    kind=_value(params,'order_type','all')
    if kind not in ('all','dine_in','parcel'):raise ValueError('Choose All, Dine-in or Parcel')
    from parcels import SalesScope
    raw_db=db
    db=SalesScope(db,kind)
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        raise ValueError('Timezone-aware clock required')
    today = now.astimezone(IST).date()
    month_now = today.replace(day=1)
    start_raw, end_raw = _value(params, 'start'), _value(params, 'end')
    if start_raw or end_raw:
        if not start_raw or not end_raw:
            raise ValueError('Select both start and end dates')
        first, last = _day(start_raw), _day(end_raw)
    else:
        raw = _value(params, 'days', '7')
        if not isinstance(raw, str) or not re.fullmatch(r'\d{1,3}', raw) or not 1 <= int(raw) <= 366:
            raise ValueError('Select 1 to 366 calendar days')
        last = today
        first = today - timedelta(days=int(raw) - 1)
    if first > last or last > today or (last - first).days >= 366:
        raise ValueError('Choose an ordered date range of up to 366 days, ending today or earlier')
    span = (last - first).days + 1
    compare_last = first - timedelta(days=1)
    compare_first = compare_last - timedelta(days=span - 1)

    month_raw = _value(params, 'month', today.strftime('%Y-%m'))
    if not re.fullmatch(r'\d{4}-\d{2}', month_raw):
        raise ValueError('Choose a valid analysis month')
    month_first = _day(month_raw + '-01')
    if month_first > month_now:
        raise ValueError('Future-month analysis is not available')
    month_last = min(_month_shift(month_first, 1) - timedelta(days=1), today)
    previous_first = _month_shift(month_first, -1)
    previous_full_last = month_first - timedelta(days=1)
    previous_last = previous_first.replace(day=min(month_last.day, previous_full_last.day)) if month_first == month_now else previous_full_last
    history_first = max(date(2000, 1, 1), _month_shift(month_first, -11))
    earliest = min(first, compare_first, history_first, previous_first)
    latest = max(last, today, month_last)
    start_utc, end_utc = _bound(earliest), _bound(latest + timedelta(days=1))

    db.execute('BEGIN')
    try:
        daily, method_rows = {}, []
        for row in db.execute("""SELECT date(closed_at,'+5 hours','+30 minutes') AS day,payment AS method,
            COUNT(*) AS bills,SUM(total_paise) AS gross_paise FROM visits WHERE status='closed'
            AND closed_at>=? AND closed_at<? GROUP BY day,payment""", (start_utc, end_utc)):
            record = dict(row); method_rows.append(record)
            bucket = daily.setdefault(record['day'], {'gross_paise': 0, 'bills': 0, 'refund_paise': 0, 'refunds': 0})
            bucket['gross_paise'] += record['gross_paise']; bucket['bills'] += record['bills']
        for row in db.execute("""SELECT date(created_at,'+5 hours','+30 minutes') AS day,
            SUM(amount_paise) AS amount,COUNT(*) AS count FROM bill_refunds
            WHERE created_at>=? AND created_at<? GROUP BY day""", (start_utc, end_utc)):
            record = dict(row)
            bucket = daily.setdefault(record['day'], {'gross_paise': 0, 'bills': 0, 'refund_paise': 0, 'refunds': 0})
            bucket['refund_paise'] = record['amount']; bucket['refunds'] = record['count']

        tax_keys = ('gst_collected_paise', 'gst_returned_paise', 'demo_gst_collected_paise',
                    'demo_gst_returned_paise', 'registered_gst_collected_paise', 'registered_gst_returned_paise')
        def blank_tax():
            return {**{key: 0 for key in tax_keys}, 'discount_paise': 0, 'invoices': 0}
        tax_daily = {}
        for row in db.execute("""SELECT date(v.closed_at,'+5 hours','+30 minutes') AS day,i.snapshot
            FROM invoices i JOIN visits v ON v.id=i.visit_id WHERE v.status='closed'
            AND v.closed_at>=? AND v.closed_at<?""", (start_utc, end_utc)):
            invoice = json.loads(row['snapshot']); tax = tax_daily.setdefault(row['day'], blank_tax())
            collected = int(invoice.get('tax_paise', 0))
            tax['gst_collected_paise'] += collected
            tax['discount_paise'] += int(invoice.get('discount_paise', 0)); tax['invoices'] += 1
            tax['demo_gst_collected_paise' if invoice.get('demo') else 'registered_gst_collected_paise'] += collected
        for row in db.execute("""SELECT date(r.created_at,'+5 hours','+30 minutes') AS day,
            r.cgst_paise+r.sgst_paise AS tax,i.snapshot FROM bill_refunds r
            LEFT JOIN invoices i ON i.visit_id=r.visit_id WHERE r.created_at>=? AND r.created_at<?""", (start_utc, end_utc)):
            tax = tax_daily.setdefault(row['day'], blank_tax()); tax['gst_returned_paise'] += row['tax']
            invoice = json.loads(row['snapshot']) if row['snapshot'] else {}
            tax['demo_gst_returned_paise' if invoice.get('demo') else 'registered_gst_returned_paise'] += row['tax']

        def day_row(day_value):
            values = daily.get(day_value.isoformat(), {'gross_paise': 0, 'bills': 0, 'refund_paise': 0, 'refunds': 0})
            tax = tax_daily.get(day_value.isoformat(), blank_tax())
            return {'day': day_value.isoformat(), **values, **tax,
                    'total_paise': values['gross_paise'] - values['refund_paise']}

        def window(start, end):
            days = [day_row(start + timedelta(days=index)) for index in range((end - start).days + 1)]
            gross = sum(row['gross_paise'] for row in days); bills = sum(row['bills'] for row in days)
            refunds = sum(row['refund_paise'] for row in days)
            output = {'days': days, 'total_paise': gross - refunds, 'gross_paise': gross,
                      'refund_paise': refunds, 'refunds': sum(row['refunds'] for row in days), 'bills': bills,
                      'average_paise': (gross + bills // 2) // bills if bills else 0,
                      'net_average_paise': (gross - refunds + bills // 2) // bills if bills else 0,
                      'discount_paise': sum(row['discount_paise'] for row in days),
                      'invoices': sum(row['invoices'] for row in days),
                      **{key: sum(row[key] for row in days) for key in tax_keys}}
            output['net_revenue_paise'] = gross - refunds - output['gst_collected_paise'] + output['gst_returned_paise']
            output['refund_rate_pct'] = round(refunds / gross * 100, 1) if gross else 0
            return output

        result = window(first, last); comparison = window(compare_first, compare_last)
        from payments import receipt_methods,outstanding_total
        actual_methods=receipt_methods(db,_bound(first),_bound(last+timedelta(days=1)))
        methods={r['method']:r for r in actual_methods}
        result['actual_received_paise']=sum(r['total_paise'] for r in actual_methods)
        result['outstanding_paise']=outstanding_total(db)

        dish_sql = """SELECT l.item_id,COALESCE(m.name,MAX(l.name)) AS name,
            COALESCE(m.category,'Uncategorised') AS category,SUM(l.qty) AS quantity,
            SUM(l.qty*l.unit_paise) AS gross_paise FROM lines l JOIN tickets t ON t.id=l.ticket_id
            JOIN visits v ON v.id=t.visit_id LEFT JOIN menu m ON m.id=l.item_id
            WHERE v.status='closed' AND l.qty>0 AND v.closed_at>=? AND v.closed_at<? GROUP BY l.item_id"""
        def dish_rows(start, end):
            return [dict(row) for row in db.execute(dish_sql, (_bound(start), _bound(end + timedelta(days=1))))]
        dishes, previous_dishes = dish_rows(first, last), dish_rows(compare_first, compare_last)
        previous_by_item = {row['item_id']: row for row in previous_dishes}
        current_by_item = {row['item_id']: row for row in dishes}
        item_value_total = sum(item['gross_paise'] for item in dishes)
        for row in dishes:
            previous_row = previous_by_item.get(row['item_id'], {})
            row['previous_quantity'] = previous_row.get('quantity', 0)
            row['previous_gross_paise'] = previous_row.get('gross_paise', 0)
            row['quantity_change'] = row['quantity'] - row['previous_quantity']
            row['quantity_change_pct'] = _pct(row['quantity'], row['previous_quantity'])
            row['share_pct'] = round(row['gross_paise'] / item_value_total * 100, 1) if item_value_total else 0
        movers = []
        for item_id in set(current_by_item) | set(previous_by_item):
            current_row, previous_row = current_by_item.get(item_id, {}), previous_by_item.get(item_id, {})
            quantity, previous_quantity = current_row.get('quantity', 0), previous_row.get('quantity', 0)
            movers.append({'item_id': item_id, 'name': current_row.get('name') or previous_row.get('name'),
                           'category': current_row.get('category') or previous_row.get('category'),
                           'quantity': quantity, 'previous_quantity': previous_quantity,
                           'quantity_change': quantity - previous_quantity,
                           'quantity_change_pct': _pct(quantity, previous_quantity),
                           'gross_paise': current_row.get('gross_paise', 0)})
        movers.sort(key=lambda row: (-abs(row['quantity_change']), -row['quantity'], row['name']))

        def categories(rows):
            grouped = {}
            for row in rows:
                bucket = grouped.setdefault(row['category'], {'category': row['category'], 'quantity': 0, 'gross_paise': 0})
                bucket['quantity'] += row['quantity']; bucket['gross_paise'] += row['gross_paise']
            return grouped
        current_categories, previous_categories = categories(dishes), categories(previous_dishes)
        category_rows, category_total = [], sum(row['gross_paise'] for row in current_categories.values())
        for name in set(current_categories) | set(previous_categories):
            current_row = current_categories.get(name, {'quantity': 0, 'gross_paise': 0})
            previous_row = previous_categories.get(name, {'quantity': 0, 'gross_paise': 0})
            category_rows.append({'category': name, 'quantity': current_row['quantity'],
                                  'gross_paise': current_row['gross_paise'],
                                  'previous_gross_paise': previous_row['gross_paise'],
                                  'change_pct': _pct(current_row['gross_paise'], previous_row['gross_paise']),
                                  'share_pct': round(current_row['gross_paise'] / category_total * 100, 1) if category_total else 0})
        category_rows.sort(key=lambda row: (-row['gross_paise'], row['category']))

        def hourly(start, end):
            output = [{'hour': hour, 'label': datetime(2000, 1, 1, hour).strftime('%I %p').lstrip('0'),
                       'gross_paise': 0, 'refund_paise': 0, 'total_paise': 0, 'bills': 0} for hour in range(24)]
            for row in db.execute("""SELECT CAST(strftime('%H',closed_at,'+5 hours','+30 minutes') AS INTEGER) AS hour,
                COUNT(*) AS bills,SUM(total_paise) AS gross FROM visits WHERE status='closed'
                AND closed_at>=? AND closed_at<? GROUP BY hour""", (_bound(start), _bound(end + timedelta(days=1)))):
                output[row['hour']]['bills'] = row['bills']; output[row['hour']]['gross_paise'] = row['gross']
            for row in db.execute("""SELECT CAST(strftime('%H',created_at,'+5 hours','+30 minutes') AS INTEGER) AS hour,
                SUM(amount_paise) AS refunds FROM bill_refunds WHERE created_at>=? AND created_at<? GROUP BY hour""",
                                  (_bound(start), _bound(end + timedelta(days=1)))):
                output[row['hour']]['refund_paise'] = row['refunds']
            for row in output:
                row['total_paise'] = row['gross_paise'] - row['refund_paise']
            return output
        hourly_rows = hourly(first, last)
        peak_hour = max(hourly_rows, key=lambda row: (row['total_paise'], row['bills'], -row['hour']))
        if peak_hour['total_paise'] <= 0: peak_hour = None
        weekday_rows = []
        for index, name in enumerate(calendar.day_name):
            selected = [row for row in result['days'] if date.fromisoformat(row['day']).weekday() == index]
            gross = sum(row['gross_paise'] for row in selected); refund = sum(row['refund_paise'] for row in selected)
            bills = sum(row['bills'] for row in selected)
            weekday_rows.append({'weekday': name, 'gross_paise': gross, 'refund_paise': refund,
                                 'total_paise': gross - refund, 'bills': bills,
                                 'average_paise': (gross + bills // 2) // bills if bills else 0})
        peak_weekday = max(weekday_rows, key=lambda row: (row['total_paise'], row['bills']))
        if peak_weekday['total_paise'] <= 0: peak_weekday = None

        ranking, previous_ranking = _ranking(dishes), _ranking(previous_dishes)
        comparison.update(previous_ranking)
        comparison.update({'range_start': compare_first.isoformat(), 'range_end': compare_last.isoformat(),
                           'total_change_paise': result['total_paise'] - comparison['total_paise'],
                           'total_change_pct': _pct(result['total_paise'], comparison['total_paise']),
                           'bills_change': result['bills'] - comparison['bills'],
                           'bills_change_pct': _pct(result['bills'], comparison['bills']),
                           'average_change_paise': result['average_paise'] - comparison['average_paise'],
                           'average_change_pct': _pct(result['average_paise'], comparison['average_paise'])})

        monthly_dishes = {}
        for row in db.execute("""SELECT strftime('%Y-%m',v.closed_at,'+5 hours','+30 minutes') AS month,
            l.item_id,COALESCE(m.name,MAX(l.name)) AS name,SUM(l.qty) AS quantity,
            SUM(l.qty*l.unit_paise) AS gross_paise FROM lines l JOIN tickets t ON t.id=l.ticket_id
            JOIN visits v ON v.id=t.visit_id LEFT JOIN menu m ON m.id=l.item_id
            WHERE v.status='closed' AND l.qty>0 AND v.closed_at>=? AND v.closed_at<? GROUP BY month,l.item_id""",
                              (_bound(history_first), _bound(month_last + timedelta(days=1)))):
            record = dict(row); monthly_dishes.setdefault(record.pop('month'), []).append(record)
        current_month, previous_month = window(month_first, month_last), window(previous_first, previous_last)
        current_month.update(_ranking(monthly_dishes.get(month_raw, [])))
        best_day = max(current_month['days'], key=lambda row: (row['total_paise'], row['day']))
        current_month.update({'month': month_raw, 'range_start': month_first.isoformat(), 'range_end': month_last.isoformat(),
                              'partial': month_first == month_now, 'best_day': best_day if best_day['total_paise'] > 0 else None,
                              'previous': {'range_start': previous_first.isoformat(), 'range_end': previous_last.isoformat(),
                                           'total_paise': previous_month['total_paise'],
                                           'change_pct': _pct(current_month['total_paise'], previous_month['total_paise'])}})
        history = []
        month_count = (month_first.year - history_first.year) * 12 + month_first.month - history_first.month + 1
        for index in range(month_count):
            history_month = _month_shift(history_first, index)
            history_last = min(_month_shift(history_month, 1) - timedelta(days=1), today)
            summary = window(history_month, history_last)
            history_ranking = _ranking(monthly_dishes.get(history_month.strftime('%Y-%m'), []))
            history.append({'month': history_month.strftime('%Y-%m'), 'total_paise': summary['total_paise'],
                            'gross_paise': summary['gross_paise'], 'refund_paise': summary['refund_paise'],
                            'bills': summary['bills'], 'items_sold': history_ranking['items_sold'],
                            'top_item': history_ranking['top_items_quantity'][0] if history_ranking['top_items_quantity'] else None,
                            'partial': history_month == month_now})
        current_month['history'] = history
        recent = [dict(row) for row in db.execute("""SELECT id,table_no,closed_at,payment,total_paise FROM visits
            WHERE status='closed' AND closed_at>=? AND closed_at<? ORDER BY closed_at DESC,id DESC LIMIT 12""",
                                                   (_bound(first), _bound(last + timedelta(days=1))))]

        if kind == 'all':
            from outlet_collections import breakdown
            result['outlet_collections'] = breakdown(raw_db, _bound(first), _bound(last+timedelta(days=1)))
        result.update(ranking)
        result['items_per_bill'] = round(result['items_sold'] / result['bills'], 1) if result['bills'] else 0
        insights = []
        if comparison['total_change_pct'] is not None:
            direction = 'up' if comparison['total_change_paise'] >= 0 else 'down'
            insights.append({'tone': 'good' if direction == 'up' else 'warn',
                             'title': f"Invoice sales {direction} {abs(comparison['total_change_pct'])}%",
                             'detail': f"Compared with the previous {span}-day period."})
        else:
            insights.append({'tone': 'neutral', 'title': 'No previous-period baseline',
                             'detail': 'This period has no comparable positive invoice baseline.'})
        if peak_weekday:
            insights.append({'tone': 'neutral', 'title': peak_weekday['weekday'] + ' leads',
                             'detail': 'Highest net invoiced sales by weekday in the selected range.'})
        if peak_hour:
            insights.append({'tone': 'neutral', 'title': peak_hour['label'] + ' is the peak hour',
                             'detail': f"{peak_hour['bills']} finalized invoices in this hour across the range."})
        if ranking['top_items_quantity']:
            leader = ranking['top_items_quantity'][0]
            insights.append({'tone': 'neutral', 'title': leader['name'] + ' is most ordered',
                             'detail': f"{leader['quantity']} quantities sold; {leader['share_pct']}% of saved item value."})
        if result['refund_paise']:
            insights.append({'tone': 'warn', 'title': f"Refund rate {result['refund_rate_pct']}%",
                             'detail': f"{result['refunds']} refund record(s) reduced net invoiced sales."})

        result.update({'comparison': comparison,
                       'methods': sorted(methods.values(), key=lambda row: (-row['total_paise'], str(row['method']))),
                       'categories': category_rows, 'item_movers': movers[:8], 'hourly': hourly_rows,
                       'weekdays': weekday_rows, 'peak_hour': peak_hour, 'peak_weekday': peak_weekday,
                       'insights': insights[:5], 'today': day_row(today), 'recent': recent,
                       'range_start': first.isoformat(), 'range_end': last.isoformat(), 'range_days': span,
                       'order_type':kind,'timezone': 'Asia/Kolkata', 'server_today': today.isoformat(),
                       'month_analysis': current_month,
                       'ranking_basis': 'Paid item quantities and saved item values before bill-level refunds; party orders excluded.',
                       'data_notes': ['Finalized dine-in and parcel invoices (including credit) only; open, cancelled and party orders excluded. Receipt-method totals use actual collection dates.',
                                      'Net invoiced sales = finalized invoice values minus refunds. Actual received money is separate; late due collections do not create another sale.',
                                      'Dish/category values use saved item prices before bill-level discounts and refunds.',
                                      'All dates and hours use India Standard Time.']})
        from online_analysis import snapshot as online_snapshot
        result['online_analysis']=online_snapshot(raw_db,first,last)
        result['online_month_analysis']=online_snapshot(raw_db,month_first,month_last)
        return result
    finally:
        db.rollback()
