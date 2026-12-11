def authorize(path,data,actor,error):
    if actor['role']!='cashier':return
    if path in ('/api/settle','/api/due-payment','/api/order','/api/table-guests','/api/floor-action','/api/parcel-create','/api/menu-photo-stage'):return
    if path=='/api/record-write' and data.get('path')=='menu':return
    if path=='/api/online-action' and data.get('action') in ('create','edit','notes','rider','timing','handover','issue'):return
    if path=='/api/thali-action' and data.get('action') in ('create','type','mark','payment','pause','resume','close','edit','customer','void_attendance','void_pass'):return
    if path=='/api/bulk-payment' and data.get('kind')=='payment':return
    if path=='/api/cancel-operation' and (data.get('kind') in ('order','guests','payment','due') or data.get('kind')=='record' and isinstance(data.get('payload'),dict) and data['payload'].get('path')=='menu'):return
    raise error('Manager approval required for this action.',403)

def redact_online(value):
    if isinstance(value,dict):
        if 'visit_id' in value and 'external_id' in value:
            value={**value,'finance':None,'settlements':[],'history':[],'bank_received':None,'deductions':None,'outstanding':None}
        return {k:redact_online(v) for k,v in value.items()}
    if isinstance(value,list):return [redact_online(v) for v in value]
    return value
