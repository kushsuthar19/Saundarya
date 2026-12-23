import io, sys, pypdf
from datetime import date
from backend.services import pdf_service as P
def txt(b): return [l.strip() for l in "\n".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(b)).pages).splitlines()]
def between(L, a, b):
    i=next((i for i,l in enumerate(L) if l.startswith(a)),0); j=next((i for i,l in enumerate(L) if l.startswith(b)),len(L)-1)
    return L[i:j+1]
# Item 0: bare Split daily bill
e={"inv_no":"INV-T1","entry_date":date(2026,12,23),"client_name":"T","phone":"","pay_method":"Split",
   "gross_total":1000,"discount":0,"net_total":1000,"remarks":None}
L=txt(P.generate_daily_invoice(e,[{"service_name":"Facial","qty":1,"price":1000}]))
print("BARE SPLIT bill:", " | ".join([l[l.index("Payment:"):] for l in L if "Payment:" in l] + between(L,"Total Services","Pending")))
e2=dict(e,pay_method="Split|Cash:400|UPI:600|Card:0")
L=txt(P.generate_daily_invoice(e2,[{"service_name":"Facial","qty":1,"price":1000}]))
print("REAL SPLIT bill:", " | ".join([l[l.index("Payment:"):] for l in L if "Payment:" in l] + between(L,"Total Services","Pending")))
# Item 17: bridal booking, advance 5000 + due 4000 + raised 1000 + lowered 500  => advance_paid 9500
pays=[{"payment_type":"Advance","amount":5000,"pay_method":"Cash","payment_date":date(2026,12,1)},
      {"payment_type":"Due Payment","amount":4000,"pay_method":"GPay/UPI","payment_date":date(2026,12,10)},
      {"payment_type":"Advance","amount":1000,"pay_method":"GPay/UPI","payment_date":date(2026,12,20)},
      {"payment_type":"Advance Reduced","amount":-500,"pay_method":"Cash","payment_date":date(2026,12,23)}]
bk={"booking_type":"Bride","job_no":"BR-T","client_name":"T","phone":"9","booking_date":date(2026,12,1),"wedding_date":date(2027,2,14),
    "pkg_amount":20000,"transport":0,"discount":0,"advance_paid":9500,"balance_due":10500,"payments":pays}
fns=[{"function_name":"Bridal","fn_date":date(2027,2,14),"fn_time":"10:00","person_count":1,"pkg_detail":"Bridal HD"}]
print("BRIDE PDF:", " | ".join(between(txt(P.generate_bridal_invoice(bk,fns)),"Grand Total","Due Amount")))
sk=dict(bk,booking_type="Sider",job_no="SD-T",pkg_amount=6000,advance_paid=3000,balance_due=3000,payments=pays[:2])
sf=[{"function_name":"Sangeet","person_name":"Mom","fn_date":date(2027,2,13),"pkg_detail":"Basic","artist_name":"6000"}]
print("SIDER PDF:", " | ".join(between(txt(P.generate_sider_invoice(sk,sf)),"Grand Total","Due Amount")))
old=dict(bk,payments=[{"payment_type":"Advance","amount":9500,"pay_method":"Cash","payment_date":date(2026,12,1)}])
print("BACKFILLED (one row):", " | ".join(between(txt(P.generate_bridal_invoice(old,fns)),"Grand Total","Due Amount")))
