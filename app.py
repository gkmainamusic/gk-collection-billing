import streamlit as st
import pandas as pd
import json
import io
import os
import base64
from datetime import date
from streamlit_gsheets import GSheetsConnection

# Optional PDF generator (if reportlab is in requirements.txt, direct PDF works; otherwise HTML print fallback works automatically)
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage, PageBreak
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    HAS_REPORTLAB = True
except ImportError:
    HAS_REPORTLAB = False

st.set_page_config(page_title="BILLORA — Business Suite", page_icon="🟣", layout="wide", initial_sidebar_state="expanded")

# --- FAST GOOGLE SHEETS CONNECTION & SESSION CACHE (INSTANT SPEED) ---
conn = st.connection("gsheets", type=GSheetsConnection)

sales_cols = [
    "Date", "Invoice_No", "Platform", "Product_Name", "SKU", "Qty",
    "Selling_Price", "GST_Rate", "Taxable_Value", "CGST", "SGST", "IGST", "Total", "Credit_Note_Ref"
]
purch_cols = ["Date", "Bill_No", "Supplier_Name", "Category", "Total_Bill_Amount", "GST_Rate", "Taxable_Amount", "ITC_Claimed"]
cat_cols = ["SKU", "Product_Name", "Buy_Cost", "Packaging_Cost", "Platform_Fee", "Profit_Margin", "Selling_Price", "Suggested_MRP", "GST_Rate", "Net_Weight_g"]

def fetch_sheet_once(worksheet_name, columns):
    try:
        df = conn.read(worksheet=worksheet_name, ttl=600)
        if df is None or df.empty:
            return pd.DataFrame(columns=columns)
        df = df.dropna(how="all")
        for col in columns:
            if col not in df.columns:
                df[col] = 0.0 if col in ["IGST", "CGST", "SGST", "Taxable_Value", "Total"] else ""
        return df[columns]
    except Exception:
        return pd.DataFrame(columns=columns)

if "db_initialized" not in st.session_state:
    st.session_state.sales_df = fetch_sheet_once("Sales", sales_cols)
    st.session_state.purch_df = fetch_sheet_once("Purchases", purch_cols)
    st.session_state.cat_df = fetch_sheet_once("Catalog", cat_cols)
    st.session_state.db_initialized = True

def force_refresh_db():
    st.cache_data.clear()
    st.session_state.sales_df = fetch_sheet_once("Sales", sales_cols)
    st.session_state.purch_df = fetch_sheet_once("Purchases", purch_cols)
    st.session_state.cat_df = fetch_sheet_once("Catalog", cat_cols)

sales_df = st.session_state.sales_df
purch_df = st.session_state.purch_df
cat_df = st.session_state.cat_df

# --- SESSION STATE INITIALIZATION ---
if "page" not in st.session_state:
    st.session_state.page = "Dashboard"
if "khata_mode" not in st.session_state:
    st.session_state.khata_mode = "Customers"
if "show_welcome_banner" not in st.session_state:
    st.session_state.show_welcome_banner = True
if "businesses_list" not in st.session_state:
    st.session_state.businesses_list = ["GK Maina Music • Tinsukia", "GK Collection • Guwahati"]
if "biz_name" not in st.session_state:
    st.session_state.biz_name = "GK Maina Music"
if "user_gstin" not in st.session_state:
    st.session_state.user_gstin = "18AQRPG5129K1ZD"
if "biz_address" not in st.session_state:
    st.session_state.biz_address = "127, Panitola FSD Supply, Jerai Chakali Bhoria, Panitola, Tinsukia, Assam - 786183"
if "biz_email" not in st.session_state:
    st.session_state.biz_email = "gkmainamusic@gmail.com"
if "biz_phone" not in st.session_state:
    st.session_state.biz_phone = "7002174148"
if "parties_list" not in st.session_state:
    st.session_state.parties_list = [
        {"Name": "Phonographic Digital Ltd. (PDL - Mumbai)", "Type": "Customer", "Phone": "", "GSTIN": "27AAJCP0626K1Z9", "Balance": 0.0, "Due_Date": str(date.today())},
        {"Name": "Meesho Customer Pool", "Type": "Customer", "Phone": "9876543210", "GSTIN": "Unregistered", "Balance": 0.0, "Due_Date": str(date.today())},
        {"Name": "Fancy Bazaar Wholesale Hub", "Type": "Vendor", "Phone": "9123456789", "GSTIN": "18AABCF1234D1Z5", "Balance": 0.0, "Due_Date": str(date.today())}
    ]
if "inv_line_items" not in st.session_state:
    st.session_state.inv_line_items = [{"title": "", "hsn": "7117", "qty": 1, "mrp": 0.0, "disc": 0.0, "gst": 3, "batch": ""}]
if "draft_invoices" not in st.session_state:
    st.session_state.draft_invoices = []
if "saved_reports" not in st.session_state:
    st.session_state.saved_reports = []
if "chat_history" not in st.session_state:
    st.session_state.chat_history = [
        {"role": "assistant", "text": "Namaste! Main Billoora AI Assistant hoon. Aap mujhse GSTR-1, GSTR-3B, PDL Royalty Invoice ya Rent RCM Self-Invoice ke baare mein pooch sakte hain."}
    ]

# --- HELPER 1: PDL GST TAX INVOICE (HTML & PDF) ---
def build_pdl_invoice_html(data):
    sig_html = (
        f'<img src="data:image/png;base64,{data["sig_b64"]}" style="max-height:55px; margin:6px 0;" /><br>'
        if data.get("sig_b64")
        else "<br><br><br>"
    )
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Tax Invoice - {data['inv_no']}</title>
        <style>
            body {{ font-family: Arial, sans-serif; color: #111827; margin: 0; padding: 24px; background: #ffffff; }}
            .inv-box {{ max-width: 800px; margin: auto; border: 1.5px solid #1e293b; padding: 24px; }}
            .header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #1e293b; padding-bottom: 12px; margin-bottom: 16px; }}
            .title {{ font-size: 22px; font-weight: 800; color: #1e293b; letter-spacing: 0.5px; }}
            .sub {{ font-size: 12px; color: #475569; margin-top: 3px; }}
            .grid2 {{ display: flex; justify-content: space-between; gap: 20px; margin-bottom: 16px; font-size: 12.5px; }}
            .box {{ width: 48%; border: 1px solid #cbd5e1; padding: 10px 12px; border-radius: 4px; }}
            .box h4 {{ margin: 0 0 6px 0; font-size: 12px; text-transform: uppercase; color: #4f46e5; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 12.5px; }}
            th, td {{ border: 1px solid #cbd5e1; padding: 8px 10px; text-align: left; }}
            th {{ background: #f1f5f9; font-weight: 700; }}
            .right {{ text-align: right; }}
            .tot-row td {{ font-weight: 800; background: #f8fafc; font-size: 13.5px; }}
            .footer {{ display: flex; justify-content: space-between; margin-top: 28px; font-size: 12px; }}
            .sig {{ text-align: right; }}
            @media print {{ body {{ padding: 0; }} .inv-box {{ border: 1.5px solid #000; }} }}
        </style>
    </head>
    <body>
        <div class="inv-box">
            <div class="header">
                <div>
                    <div class="title">{data['seller_name']}</div>
                    <div class="sub">Proprietor: Golap Gogoi</div>
                    <div class="sub">{data['seller_addr']}</div>
                    <div class="sub"><b>GSTIN:</b> {data['seller_gstin']} | <b>State:</b> Assam (18)</div>
                    <div class="sub">Email: {data['seller_email']} | Mob: {data['seller_phone']}</div>
                </div>
                <div style="text-align:right;">
                    <div style="font-size:20px; font-weight:800; color:#4f46e5;">TAX INVOICE</div>
                    <div class="sub"><b>Invoice No:</b> {data['inv_no']}</div>
                    <div class="sub"><b>Invoice Date:</b> {data['inv_date']}</div>
                    <div class="sub"><b>Credit Note Ref:</b> {data['cn_ref']}</div>
                    <div class="sub"><b>Place of Supply:</b> {data['pos']}</div>
                </div>
            </div>

            <div class="grid2">
                <div class="box">
                    <h4>Billed To (Recipient)</h4>
                    <b>{data['buyer_name']}</b><br>
                    {data['buyer_addr']}<br>
                    <b>GSTIN/UIN:</b> {data['buyer_gstin']}<br>
                    <b>CIN:</b> {data['buyer_cin']}<br>
                    <b>State:</b> {data['pos']}
                </div>
                <div class="box">
                    <h4>Bank Details for Payment</h4>
                    <b>Account Name:</b> {data['bank_acc_name']}<br>
                    <b>Bank Name:</b> {data['bank_name']}<br>
                    <b>A/C Number:</b> {data['bank_acc_no']}<br>
                    <b>IFSC Code:</b> {data['bank_ifsc']}
                </div>
            </div>

            <table>
                <thead>
                    <tr>
                        <th style="width:6%;">S.No</th>
                        <th style="width:44%;">Description of Service</th>
                        <th style="width:12%;">SAC Code</th>
                        <th class="right" style="width:14%;">Taxable Value (₹)</th>
                        <th class="right" style="width:10%;">IGST %</th>
                        <th class="right" style="width:14%;">IGST Amt (₹)</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td>1</td>
                        <td>{data['desc']}<br><small style="color:#64748b;">Ref: {data['cn_ref']}</small></td>
                        <td>{data['sac']}</td>
                        <td class="right">{data['taxable']:,.2f}</td>
                        <td class="right">{data['gst_rate']}%</td>
                        <td class="right">{data['igst']:,.2f}</td>
                    </tr>
                    <tr class="tot-row">
                        <td colspan="3" class="right">Grand Total Invoice Value (INR)</td>
                        <td class="right">₹{data['taxable']:,.2f}</td>
                        <td></td>
                        <td class="right">₹{data['total']:,.2f}</td>
                    </tr>
                </tbody>
            </table>

            <div style="margin-top:12px; font-size:11.5px; color:#475569;">
                <b>Declaration:</b> We declare that this invoice shows the actual price of the services described and that all particulars are true and correct. Tax is payable on Forward Charge basis (IGST).
            </div>

            <div class="footer">
                <div>
                    <b>Terms:</b><br>
                    1. Subject to Tinsukia / Guwahati (Assam) Jurisdiction.<br>
                    2. Please quote Invoice No. during NEFT/IMPS remittance.
                </div>
                <div class="sig">
                    <b>For {data['seller_name']}</b><br>
                    {sig_html}
                    __________________________<br>
                    Authorised Signatory (Golap Gogoi)
                </div>
            </div>
        </div>
    </body>
    </html>
    """

def build_pdl_invoice_pdf(data):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=32, leftMargin=32, topMargin=32, bottomMargin=32)
    styles = getSampleStyleSheet()
    elements = []

    normal = ParagraphStyle("N", parent=styles["Normal"], fontSize=9.5, leading=13)
    bold_r = ParagraphStyle("BR", parent=styles["Normal"], fontSize=10, alignment=2)

    hdr = [
        [
            Paragraph(f"<b>{data['seller_name']}</b><br/>Proprietor: Golap Gogoi<br/>{data['seller_addr']}<br/><b>GSTIN:</b> {data['seller_gstin']} | State: Assam (18)<br/>Email: {data['seller_email']} | Mob: {data['seller_phone']}", normal),
            Paragraph(f"<font size=14 color='#4f46e5'><b>TAX INVOICE</b></font><br/><b>Invoice No:</b> {data['inv_no']}<br/><b>Date:</b> {data['inv_date']}<br/><b>Credit Note Ref:</b> {data['cn_ref']}<br/><b>POS:</b> {data['pos']}", bold_r)
        ]
    ]
    t_hdr = Table(hdr, colWidths=[310, 220])
    t_hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, colors.HexColor("#1e293b")), ("BOTTOMPADDING", (0, 0), (-1, 0), 10)]))
    elements.append(t_hdr)
    elements.append(Spacer(1, 12))

    party_tbl = Table([
        [
            Paragraph(f"<b>BILLED TO:</b><br/><b>{data['buyer_name']}</b><br/>{data['buyer_addr']}<br/><b>GSTIN:</b> {data['buyer_gstin']}<br/><b>CIN:</b> {data['buyer_cin']}", normal),
            Paragraph(f"<b>BANK DETAILS:</b><br/><b>A/C Name:</b> {data['bank_acc_name']}<br/><b>Bank:</b> {data['bank_name']}<br/><b>A/C No:</b> {data['bank_acc_no']}<br/><b>IFSC:</b> {data['bank_ifsc']}", normal)
        ]
    ], colWidths=[290, 240])
    party_tbl.setStyle(TableStyle([("BOX", (0, 0), (0, 0), 0.5, colors.grey), ("BOX", (1, 0), (1, 0), 0.5, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("PADDING", (0, 0), (-1, -1), 8)]))
    elements.append(party_tbl)
    elements.append(Spacer(1, 14))

    items_data = [
        ["S.No", "Description of Service", "SAC", "Taxable (Rs.)", "IGST %", "IGST (Rs.)", "Total (Rs.)"],
        ["1", Paragraph(f"{data['desc']}<br/>(Ref: {data['cn_ref']})", normal), data['sac'], f"{data['taxable']:,.2f}", f"{data['gst_rate']}%", f"{data['igst']:,.2f}", f"{data['total']:,.2f}"],
        ["", "Grand Total Invoice Value (INR)", "", f"{data['taxable']:,.2f}", "", f"{data['igst']:,.2f}", f"Rs. {data['total']:,.2f}"]
    ]
    t_items = Table(items_data, colWidths=[35, 200, 50, 70, 45, 60, 70])
    t_items.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ff")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ALIGN", (3, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.append(t_items)
    elements.append(Spacer(1, 16))
    elements.append(Paragraph("<b>Declaration:</b> We declare that this invoice shows the actual price of the services described and that all particulars are true and correct.", normal))
    elements.append(Spacer(1, 20))
    elements.append(Paragraph(f"<b>For {data['seller_name']}</b>", bold_r))
    if data.get("sig_bytes"):
        sig_img = RLImage(io.BytesIO(data["sig_bytes"]), width=110, height=42)
        sig_img.hAlign = "RIGHT"
        elements.append(sig_img)
    else:
        elements.append(Spacer(1, 30))
    elements.append(Paragraph("Authorised Signatory (Golap Gogoi)", bold_r))

    doc.build(elements)
    return buf.getvalue()

# --- HELPER 2: MONTHLY RENT SELF-INVOICE (u/s 31(3)(f)) + PAYMENT VOUCHER (u/s 31(3)(g)) HTML & PDF ---
def build_rent_self_invoice_html(data):
    sig_html = (
        f'<img src="data:image/png;base64,{data["sig_b64"]}" style="max-height:55px; margin:6px 0;" /><br>'
        if data.get("sig_b64")
        else "<br><br><br>"
    )
    elec_row = ""
    if data["elec_amt"] > 0:
        elec_row = f"""
        <tr>
            <td>2</td>
            <td>Electricity / Utility Charges (Actual Meter — Exempt from GST)</td>
            <td>—</td>
            <td class="right">{data['elec_amt']:,.2f}</td>
            <td class="right">0.00</td>
            <td class="right">0.00</td>
            <td class="right">{data['elec_amt']:,.2f}</td>
        </tr>
        """
    elec_voucher_row = ""
    if data["elec_amt"] > 0:
        elec_voucher_row = f"""
        <tr>
            <td style="font-weight:700; width:35%;">Electricity / Utility Paid (Exempt)</td>
            <td>₹{data['elec_amt']:,.2f}</td>
        </tr>
        """
    total_paid_landlord = data["rent_amt"] + data["elec_amt"]
    txn_display = data.get("txn_id") or "N/A"
    voucher_no = data.get("voucher_no") or "PV/26-27/001"

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>RCM Self-Invoice &amp; Payment Voucher - {data['inv_no']}</title>
        <style>
            body {{ font-family: Arial, sans-serif; color: #111827; margin: 0; padding: 24px; background: #ffffff; }}
            .inv-box {{ max-width: 800px; margin: 0 auto 24px auto; border: 1.5px solid #1e293b; padding: 24px; }}
            .page-break {{ page-break-before: always; }}
            .header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #1e293b; padding-bottom: 12px; margin-bottom: 14px; }}
            .title {{ font-size: 20px; font-weight: 800; color: #1e293b; }}
            .sub {{ font-size: 12px; color: #475569; margin-top: 3px; }}
            .rcm-badge {{ background: #fef3c7; color: #92400e; border: 1px solid #f59e0b; padding: 4px 10px; font-size: 11px; font-weight: 700; border-radius: 4px; display: inline-block; margin-top: 6px; }}
            .pv-badge {{ background: #eef2ff; color: #3730a3; border: 1px solid #6366f1; padding: 4px 10px; font-size: 11px; font-weight: 700; border-radius: 4px; display: inline-block; margin-top: 6px; }}
            .grid2 {{ display: flex; justify-content: space-between; gap: 20px; margin-bottom: 16px; font-size: 12.5px; }}
            .box {{ width: 48%; border: 1px solid #cbd5e1; padding: 10px 12px; border-radius: 4px; }}
            .box h4 {{ margin: 0 0 6px 0; font-size: 11.5px; text-transform: uppercase; color: #4f46e5; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 12px; }}
            th, td {{ border: 1px solid #cbd5e1; padding: 8px 8px; text-align: left; }}
            th {{ background: #f1f5f9; font-weight: 700; }}
            .right {{ text-align: right; }}
            .tot-row td {{ font-weight: 800; background: #f8fafc; font-size: 13px; }}
            .footer {{ display: flex; justify-content: space-between; margin-top: 26px; font-size: 12px; }}
            .sig {{ text-align: right; }}
            @media print {{ body {{ padding: 0; }} .inv-box {{ border: 1.5px solid #000; margin-bottom: 0; }} }}
        </style>
    </head>
    <body>
        <!-- PAGE 1: RCM SELF-INVOICE (u/s 31(3)(f)) -->
        <div class="inv-box">
            <div class="header">
                <div>
                    <div class="title">TAX INVOICE (SELF-INVOICE UNDER RCM)</div>
                    <div class="sub">Issued under Section 31(3)(f) of the CGST Act, 2017</div>
                    <div class="rcm-badge">TAX PAYABLE UNDER REVERSE CHARGE: YES (18% GST)</div>
                </div>
                <div style="text-align:right;">
                    <div class="sub"><b>Self-Invoice No:</b> {data['inv_no']}</div>
                    <div class="sub"><b>Invoice Date:</b> {data['inv_date']}</div>
                    <div class="sub"><b>Rent Period:</b> {data['rent_period']}</div>
                    <div class="sub"><b>Payment Mode:</b> {data['pay_mode']}</div>
                </div>
            </div>

            <div class="grid2">
                <div class="box">
                    <h4>Supplier (Unregistered Landlord)</h4>
                    <b>{data['landlord_name']}</b><br>
                    {data['landlord_addr']}<br>
                    <b>GSTIN:</b> Unregistered<br>
                    <b>State:</b> Assam (18)
                </div>
                <div class="box">
                    <h4>Recipient (Self-Invoice Issuer)</h4>
                    <b>{data['buyer_name']}</b> (Prop: Golap Gogoi)<br>
                    {data['buyer_addr']}<br>
                    <b>GSTIN:</b> {data['buyer_gstin']}<br>
                    <b>Place of Supply:</b> Assam (18)
                </div>
            </div>

            <table>
                <thead>
                    <tr>
                        <th style="width:5%;">S.No</th>
                        <th style="width:36%;">Description of Service</th>
                        <th style="width:9%;">SAC</th>
                        <th class="right" style="width:13%;">Taxable (₹)</th>
                        <th class="right" style="width:12%;">CGST 9% (₹)</th>
                        <th class="right" style="width:12%;">SGST 9% (₹)</th>
                        <th class="right" style="width:13%;">Total GST (₹)</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td>1</td>
                        <td>Commercial Office Rent ({data['rent_period']})</td>
                        <td>997212</td>
                        <td class="right">{data['rent_amt']:,.2f}</td>
                        <td class="right">{data['cgst']:,.2f}</td>
                        <td class="right">{data['sgst']:,.2f}</td>
                        <td class="right">{data['total_rcm']:,.2f}</td>
                    </tr>
                    {elec_row}
                    <tr class="tot-row">
                        <td colspan="3" class="right">Payable to Landlord: ₹{total_paid_landlord:,.2f} | RCM Tax Payable to Govt:</td>
                        <td class="right">₹{data['rent_amt']:,.2f}</td>
                        <td class="right">₹{data['cgst']:,.2f}</td>
                        <td class="right">₹{data['sgst']:,.2f}</td>
                        <td class="right">₹{data['total_rcm']:,.2f}</td>
                    </tr>
                </tbody>
            </table>

            <div style="margin-top:12px; font-size:11.5px; color:#475569;">
                <b>GSTR-3B Compliance Note:</b> Tax is payable on Reverse Charge basis by the Recipient (Not to be reported in GSTR-1). Report Taxable Value ₹{data['rent_amt']:,.2f}, CGST ₹{data['cgst']:,.2f}, SGST ₹{data['sgst']:,.2f} in <b>Table 3.1(d)</b> and claim eligible ITC of ₹{data['total_rcm']:,.2f} in <b>Table 4(A)(3)</b>.
            </div>

            <div class="footer">
                <div>
                    <b>Internal Record Copy</b><br>
                    Retain for GST records &amp; ITC verification.<br>
                    Linked Payment Voucher: <b>{voucher_no}</b>
                </div>
                <div class="sig">
                    <b>For {data['buyer_name']}</b><br>
                    {sig_html}
                    __________________________<br>
                    Authorised Signatory (Golap Gogoi)
                </div>
            </div>
        </div>

        <!-- PAGE 2: PAYMENT VOUCHER (u/s 31(3)(g)) -->
        <div class="inv-box page-break">
            <div class="header">
                <div>
                    <div class="title">PAYMENT VOUCHER (RCM)</div>
                    <div class="sub">Issued under Section 31(3)(g) of the CGST Act, 2017</div>
                    <div class="pv-badge">UNREGISTERED SUPPLIER RENT PAYMENT RECORD</div>
                </div>
                <div style="text-align:right;">
                    <div class="sub"><b>Voucher No:</b> {voucher_no}</div>
                    <div class="sub"><b>Payment Date:</b> {data['inv_date']}</div>
                    <div class="sub"><b>Ref. Self-Invoice:</b> {data['inv_no']}</div>
                </div>
            </div>

            <div style="font-size:12.5px; margin-bottom:14px;">
                <b>Issuer (Recipient):</b> {data['buyer_name']} (Prop: Golap Gogoi) | <b>GSTIN:</b> {data['buyer_gstin']} | <b>State:</b> Assam (18)<br>
                <span style="color:#475569;">{data['buyer_addr']}</span>
            </div>

            <table>
                <tbody>
                    <tr>
                        <td style="font-weight:700; width:35%;">Paid To (Supplier)</td>
                        <td><b>{data['landlord_name']}</b></td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Supplier Address</td>
                        <td>{data['landlord_addr']}</td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Supplier GSTIN</td>
                        <td>Unregistered</td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Particulars</td>
                        <td>Monthly Office Rent for {data['rent_period']} (SAC: 997212)</td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Rent Amount Paid to Supplier</td>
                        <td><b>₹{data['rent_amt']:,.2f}</b></td>
                    </tr>
                    {elec_voucher_row}
                    <tr>
                        <td style="font-weight:700;">Total Amount Paid to Supplier</td>
                        <td><b>₹{total_paid_landlord:,.2f}</b></td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Payment Mode</td>
                        <td>{data['pay_mode']}</td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">Transaction ID / UTR</td>
                        <td>{txn_display}</td>
                    </tr>
                    <tr>
                        <td style="font-weight:700;">RCM GST Liability (Payable to Govt)</td>
                        <td><b>₹{data['total_rcm']:,.2f}</b> (CGST 9%: ₹{data['cgst']:,.2f} + SGST 9%: ₹{data['sgst']:,.2f})</td>
                    </tr>
                </tbody>
            </table>

            <div class="footer">
                <div>
                    <b>Declaration:</b><br>
                    Payment made to unregistered supplier under Reverse Charge.<br>
                    No landlord signature is required u/s 31(3)(g).
                </div>
                <div class="sig">
                    <b>For {data['buyer_name']}</b><br>
                    {sig_html}
                    __________________________<br>
                    Authorised Signatory (Golap Gogoi)
                </div>
            </div>
        </div>
    </body>
    </html>
    """

def build_rent_self_invoice_pdf(data):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=32, leftMargin=32, topMargin=32, bottomMargin=32)
    styles = getSampleStyleSheet()
    elements = []

    normal = ParagraphStyle("RN", parent=styles["Normal"], fontSize=9.5, leading=13)
    bold_r = ParagraphStyle("RBR", parent=styles["Normal"], fontSize=10, alignment=2)

    voucher_no = data.get("voucher_no") or "PV/26-27/001"
    txn_display = data.get("txn_id") or "N/A"
    total_paid_landlord = data["rent_amt"] + data["elec_amt"]

    # ==========================================
    # PAGE 1: RCM SELF-INVOICE (u/s 31(3)(f))
    # ==========================================
    hdr = [
        [
            Paragraph("<b><font size=13>TAX INVOICE (SELF-INVOICE UNDER RCM)</font></b><br/>Issued u/s 31(3)(f) of CGST Act, 2017<br/><b>Tax Payable under Reverse Charge: YES (18%)</b>", normal),
            Paragraph(f"<b>Self-Invoice No:</b> {data['inv_no']}<br/><b>Date:</b> {data['inv_date']}<br/><b>Period:</b> {data['rent_period']}<br/><b>Mode:</b> {data['pay_mode']}", bold_r)
        ]
    ]
    t_hdr = Table(hdr, colWidths=[310, 220])
    t_hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, colors.HexColor("#1e293b")), ("BOTTOMPADDING", (0, 0), (-1, 0), 10)]))
    elements.append(t_hdr)
    elements.append(Spacer(1, 12))

    party_tbl = Table([
        [
            Paragraph(f"<b>SUPPLIER (UNREGISTERED LANDLORD):</b><br/><b>{data['landlord_name']}</b><br/>{data['landlord_addr']}<br/><b>GSTIN:</b> Unregistered | State: Assam (18)", normal),
            Paragraph(f"<b>RECIPIENT (ISSUER):</b><br/><b>{data['buyer_name']}</b><br/>{data['buyer_addr']}<br/><b>GSTIN:</b> {data['buyer_gstin']} | POS: Assam (18)", normal)
        ]
    ], colWidths=[265, 265])
    party_tbl.setStyle(TableStyle([("BOX", (0, 0), (0, 0), 0.5, colors.grey), ("BOX", (1, 0), (1, 0), 0.5, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("PADDING", (0, 0), (-1, -1), 8)]))
    elements.append(party_tbl)
    elements.append(Spacer(1, 14))

    rows = [
        ["S.No", "Description of Service", "SAC", "Taxable (Rs.)", "CGST 9%", "SGST 9%", "RCM Tax (Rs.)"],
        ["1", Paragraph(f"Commercial Office Rent ({data['rent_period']})", normal), "997212", f"{data['rent_amt']:,.2f}", f"{data['cgst']:,.2f}", f"{data['sgst']:,.2f}", f"{data['total_rcm']:,.2f}"]
    ]
    if data["elec_amt"] > 0:
        rows.append(["2", Paragraph("Electricity / Utility Charges (Exempt from GST)", normal), "-", f"{data['elec_amt']:,.2f}", "0.00", "0.00", "0.00"])
    rows.append(["", "Total RCM Payable to Govt / Claimable ITC", "", f"{data['rent_amt']:,.2f}", f"{data['cgst']:,.2f}", f"{data['sgst']:,.2f}", f"Rs. {data['total_rcm']:,.2f}"])

    t_items = Table(rows, colWidths=[32, 200, 48, 65, 58, 58, 69])
    t_items.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ff")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ALIGN", (3, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.append(t_items)
    elements.append(Spacer(1, 14))
    elements.append(Paragraph(f"<b>Amount Payable to Landlord:</b> Rs. {total_paid_landlord:,.2f} &nbsp;|&nbsp; <b>Ref. Payment Voucher:</b> {voucher_no}", normal))
    elements.append(Spacer(1, 6))
    elements.append(Paragraph(f"<b>GSTR-3B Note:</b> Not to be reported in GSTR-1. Enter Taxable Rs.{data['rent_amt']:,.2f}, CGST Rs.{data['cgst']:,.2f}, SGST Rs.{data['sgst']:,.2f} in Table 3.1(d) &amp; claim ITC of Rs.{data['total_rcm']:,.2f} in Table 4(A)(3).", normal))
    elements.append(Spacer(1, 22))
    elements.append(Paragraph(f"<b>For {data['buyer_name']}</b>", bold_r))
    if data.get("sig_bytes"):
        sig_img = RLImage(io.BytesIO(data["sig_bytes"]), width=110, height=42)
        sig_img.hAlign = "RIGHT"
        elements.append(sig_img)
    else:
        elements.append(Spacer(1, 30))
    elements.append(Paragraph("Authorised Signatory (Golap Gogoi)", bold_r))

    # ==========================================
    # PAGE 2: PAYMENT VOUCHER (u/s 31(3)(g))
    # ==========================================
    elements.append(PageBreak())

    pv_hdr = [
        [
            Paragraph("<b><font size=14>PAYMENT VOUCHER (RCM)</font></b><br/>Issued under Section 31(3)(g) of the CGST Act, 2017", normal),
            Paragraph(f"<b>Voucher No:</b> {voucher_no}<br/><b>Payment Date:</b> {data['inv_date']}<br/><b>Ref. Self-Invoice:</b> {data['inv_no']}", bold_r)
        ]
    ]
    t_pv_hdr = Table(pv_hdr, colWidths=[310, 220])
    t_pv_hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, colors.HexColor("#1e293b")), ("BOTTOMPADDING", (0, 0), (-1, 0), 10)]))
    elements.append(t_pv_hdr)
    elements.append(Spacer(1, 12))

    elements.append(Paragraph(f"<b>{data['buyer_name']}</b> (Prop: Golap Gogoi)<br/>{data['buyer_addr']}<br/><b>GSTIN:</b> {data['buyer_gstin']} | State: Assam (18)", normal))
    elements.append(Spacer(1, 14))

    pv_rows = [
        [Paragraph("<b>Paid To (Supplier)</b>", normal), Paragraph(str(data["landlord_name"]), normal)],
        [Paragraph("<b>Supplier Address</b>", normal), Paragraph(str(data["landlord_addr"]), normal)],
        [Paragraph("<b>Supplier GSTIN</b>", normal), Paragraph("Unregistered", normal)],
        [Paragraph("<b>Particulars</b>", normal), Paragraph(f"Monthly Office Rent for {data['rent_period']} (SAC: 997212)", normal)],
        [Paragraph("<b>Rent Amount Paid</b>", normal), Paragraph(f"Rs. {data['rent_amt']:,.2f}", normal)],
    ]
    if data["elec_amt"] > 0:
        pv_rows.append([Paragraph("<b>Electricity Paid (Exempt)</b>", normal), Paragraph(f"Rs. {data['elec_amt']:,.2f}", normal)])
    pv_rows.extend([
        [Paragraph("<b>Total Paid to Supplier</b>", normal), Paragraph(f"<b>Rs. {total_paid_landlord:,.2f}</b>", normal)],
        [Paragraph("<b>Payment Mode</b>", normal), Paragraph(str(data["pay_mode"]), normal)],
        [Paragraph("<b>Transaction ID / UTR</b>", normal), Paragraph(str(txn_display), normal)],
        [Paragraph("<b>RCM GST Liability</b>", normal), Paragraph(f"<b>Rs. {data['total_rcm']:,.2f}</b> (CGST 9%: Rs. {data['cgst']:,.2f} + SGST 9%: Rs. {data['sgst']:,.2f})", normal)],
    ])

    t_pv = Table(pv_rows, colWidths=[175, 355])
    t_pv.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f8fafc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 7),
    ]))
    elements.append(t_pv)
    elements.append(Spacer(1, 14))
    elements.append(Paragraph("<b>Note:</b> Issued by Recipient for payment to unregistered supplier under Reverse Charge (u/s 31(3)(g)). Landlord signature is not required.", normal))
    elements.append(Spacer(1, 22))
    elements.append(Paragraph(f"<b>For {data['buyer_name']}</b>", bold_r))
    if data.get("sig_bytes"):
        sig_img2 = RLImage(io.BytesIO(data["sig_bytes"]), width=110, height=42)
        sig_img2.hAlign = "RIGHT"
        elements.append(sig_img2)
    else:
        elements.append(Spacer(1, 30))
    elements.append(Paragraph("Authorised Signatory (Golap Gogoi)", bold_r))

    doc.build(elements)
    return buf.getvalue()

# --- PREMIUM CSS ---
st.markdown("""
<style>
    @import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');

    html, body, [class*="css"], .stApp, button, input, select, textarea {
        font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif !important;
    }

    header[data-testid="stHeader"] {
        background: transparent !important;
        height: 1.5rem !important;
    }
    .stApp {
        background-color: #f4f6fa !important;
        color: #0f172a !important;
    }
    .block-container {
        padding-top: 2.8rem !important;
        padding-bottom: 3rem !important;
        max-width: 97% !important;
    }

    section[data-testid="stSidebar"] {
        background-color: #ffffff !important;
        border-right: 1px solid #e2e8f0 !important;
        width: 255px !important;
    }
    section[data-testid="stSidebar"] .block-container {
        padding-top: 1.2rem !important;
        padding-left: 0.85rem !important;
        padding-right: 0.85rem !important;
    }

    section[data-testid="stSidebar"] .stButton {
        margin-bottom: -5px !important;
    }
    section[data-testid="stSidebar"] .stButton > button {
        width: 100% !important;
        display: flex !important;
        justify-content: flex-start !important;
        text-align: left !important;
        background-color: transparent !important;
        color: #475569 !important;
        border: 1px solid transparent !important;
        border-radius: 9px !important;
        padding: 7px 12px !important;
        font-size: 13.5px !important;
        font-weight: 600 !important;
        box-shadow: none !important;
        transition: all 0.12s ease !important;
    }
    section[data-testid="stSidebar"] .stButton > button > div {
        width: 100% !important;
        display: flex !important;
        justify-content: flex-start !important;
        text-align: left !important;
    }
    section[data-testid="stSidebar"] .stButton > button p {
        font-family: 'Plus Jakarta Sans', sans-serif !important;
        font-size: 13.5px !important;
        font-weight: 600 !important;
        margin: 0 !important;
        text-align: left !important;
    }
    section[data-testid="stSidebar"] .stButton > button:hover {
        background-color: #f1f5f9 !important;
        color: #0f172a !important;
    }
    section[data-testid="stSidebar"] .stButton > button[kind="primary"] {
        background-color: #eef2ff !important;
        color: #4f46e5 !important;
        border: 1.5px solid #6366f1 !important;
        font-weight: 700 !important;
    }

    section[data-testid="stSidebar"] div[data-testid="stExpander"] {
        border: none !important;
        background: transparent !important;
        box-shadow: none !important;
        margin-bottom: -5px !important;
    }
    section[data-testid="stSidebar"] div[data-testid="stExpander"] details {
        border: none !important;
        background: transparent !important;
    }
    section[data-testid="stSidebar"] div[data-testid="stExpander"] summary {
        padding: 7px 12px !important;
        border-radius: 9px !important;
        color: #475569 !important;
        font-weight: 600 !important;
        font-size: 13.5px !important;
    }
    section[data-testid="stSidebar"] div[data-testid="stExpander"] summary:hover {
        background-color: #f1f5f9 !important;
        color: #0f172a !important;
    }
    section[data-testid="stSidebar"] div[data-testid="stExpanderDetails"] {
        padding: 4px 0px 6px 12px !important;
        border-left: 2px solid #e2e8f0 !important;
        margin-left: 16px !important;
    }

    div[data-testid="stPopover"] > button {
        background-color: #0f766e !important;
        color: #ffffff !important;
        border: none !important;
        border-radius: 8px !important;
        font-weight: 700 !important;
        font-size: 13.5px !important;
        padding: 7px 18px !important;
        box-shadow: 0 2px 5px rgba(15, 118, 110, 0.25) !important;
    }
    div[data-testid="stPopover"] > button p {
        color: #ffffff !important;
        font-weight: 700 !important;
    }
    div[data-testid="stPopoverBody"] {
        background-color: #ffffff !important;
        border: 1px solid #e2e8f0 !important;
        border-radius: 12px !important;
        box-shadow: 0 12px 28px rgba(15, 23, 42, 0.12) !important;
        padding: 8px !important;
        min-width: 210px !important;
    }
    div[data-testid="stPopoverBody"] .stButton {
        margin-bottom: 2px !important;
    }
    div[data-testid="stPopoverBody"] .stButton > button {
        background-color: transparent !important;
        color: #334155 !important;
        border: none !important;
        box-shadow: none !important;
        width: 100% !important;
        display: flex !important;
        justify-content: flex-start !important;
        text-align: left !important;
        padding: 8px 12px !important;
        font-size: 13.5px !important;
        font-weight: 500 !important;
        border-radius: 8px !important;
    }
    div[data-testid="stPopoverBody"] .stButton > button > div {
        justify-content: flex-start !important;
        text-align: left !important;
    }
    div[data-testid="stPopoverBody"] .stButton > button:hover {
        background-color: #f1f5f9 !important;
        color: #4f46e5 !important;
    }

    div[data-testid="stMainBlockContainer"] .stButton > button[kind="primary"],
    div[data-testid="stMainBlockContainer"] .stDownloadButton > button[kind="primary"] {
        background: linear-gradient(90deg, #6d28d9 0%, #4f46e5 100%) !important;
        color: #ffffff !important;
        border: none !important;
        border-radius: 9px !important;
        font-weight: 600 !important;
        padding: 8px 18px !important;
        box-shadow: 0 2px 6px rgba(109, 40, 217, 0.25) !important;
    }

    .welcome-banner {
        background: linear-gradient(135deg, #6366f1 0%, #7c3aed 100%);
        border-radius: 16px;
        padding: 22px 26px;
        color: #ffffff;
        margin-bottom: 16px;
        box-shadow: 0 8px 20px rgba(99, 102, 241, 0.18);
    }
    .welcome-step {
        background: rgba(255, 255, 255, 0.15);
        border: 1px solid rgba(255, 255, 255, 0.25);
        border-radius: 10px;
        padding: 10px 14px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        margin-bottom: 8px;
        font-size: 13px;
        font-weight: 600;
    }

    .biz-selector {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 10px;
        padding: 5px 14px;
        display: inline-flex;
        align-items: center;
        gap: 10px;
        box-shadow: 0 1px 2px rgba(0,0,0,0.03);
    }
    .biz-icon {
        background: #4f46e5;
        color: white;
        border-radius: 7px;
        padding: 4px 8px;
        font-size: 12px;
        font-weight: 700;
    }

    .b-section-box {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 14px;
        padding: 20px;
        margin-bottom: 18px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.02);
    }
    .b-metric-card {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 14px;
        padding: 16px 18px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.02);
        height: 100%;
    }
    .b-plat-card {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 14px;
        padding: 16px;
        margin-bottom: 10px;
        min-height: 155px;
    }
    .b-plat-card-active {
        background: #ffffff;
        border: 1.5px solid #10b981;
        border-radius: 14px;
        padding: 16px;
        margin-bottom: 10px;
        min-height: 155px;
        box-shadow: 0 4px 12px rgba(16,185,129,0.06);
    }
    .pill-b2c {
        background: #eef2ff;
        color: #4f46e5;
        font-size: 10.5px;
        font-weight: 700;
        padding: 3px 9px;
        border-radius: 12px;
        display: inline-block;
        margin-bottom: 10px;
    }
    .gstr2b-green-box {
        background: #f0fdf4;
        border: 1px solid #bbf7d0;
        border-radius: 14px;
        padding: 18px 20px;
        margin-bottom: 18px;
    }
    .empty-state-box {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 14px;
        padding: 40px 20px;
        text-align: center;
        color: #64748b;
        margin-top: 12px;
    }
    .restore-banner {
        background: #eef2ff;
        border: 1px solid #c7d2fe;
        color: #4338ca;
        padding: 10px 16px;
        border-radius: 10px;
        font-size: 12.5px;
        display: flex;
        justify-content: space-between;
        align-items
