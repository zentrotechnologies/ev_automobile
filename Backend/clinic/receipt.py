from io import BytesIO
from textwrap import wrap

from django.http import FileResponse
from django.utils import timezone
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas


def receipt(acceptance, business):
    p = acceptance.proof
    v = p["vehicle"]
    output = BytesIO()
    c = Canvas(output, pagesize=A4)
    c.setTitle(acceptance.reference)
    c.setFillColorRGB(0.85, 0.24, 0.08)
    c.rect(0, 830, 596, 12, stroke=0, fill=1)
    if business.logo:
        c.drawImage(
            business.logo.path, 460, 752, 90, 60, preserveAspectRatio=True, mask="auto"
        )
    c.setFont("Helvetica-Bold", 18)
    c.drawString(42, 788, "Vehicle delivery confirmation")
    c.setFillColorRGB(0.12, 0.14, 0.18)
    y = 755
    for label, value in [
        ("Service centre", business.name),
        ("Receipt", acceptance.reference),
        ("Customer", f"{p['name']}  /  {p['mobile']}"),
        ("Vehicle", f"{v['brand_name']} {v['model']}   {v['registration']}"),
        ("Booking and job", p["booking"] + "   " + p["job"]),
        ("Service summary", p["summary"]),
        ("Delivery", p["delivery"] + "   " + p["method"]),
        (
            "Address",
            ", ".join(
                p["address"][k]
                for k in ("address", "landmark", "pin")
                if p["address"].get(k)
            )
            or "Service centre",
        ),
        ("Handed over by", p["delivered_by"]),
        ("Handed over at", p["handover_at"]),
        ("Declaration", p["declaration"]),
        (
            "Confirmed",
            str(timezone.localtime(acceptance.created)) + "   /   " + p["verification"],
        ),
        ("Customer remarks", p["remarks"] or "-"),
        (
            "Scope",
            "Confirms physical receipt only. Warranty rights and unresolved service issues are unaffected.",
        ),
    ]:
        if y < 90:
            c.showPage()
            y = 790
        c.setFont("Helvetica-Bold", 10)
        c.drawString(42, y, label)
        y -= 16
        for line in wrap(str(value), 83):
            if y < 45:
                c.showPage()
                y = 790
            c.setFont("Helvetica", 11)
            c.drawString(42, y, line)
            y -= 15
        y -= 10
    c.save()
    output.seek(0)
    return FileResponse(
        output, as_attachment=True, filename=acceptance.reference + ".pdf"
    )
