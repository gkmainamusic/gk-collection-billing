import streamlit as st
import pandas as pd
import json
import io
import os
import base64
import html
import hashlib
import hmac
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

_app_page_icon = "logo.png" if os.path.exists("logo.png") else "🟣"
st.set_page_config(page_title="GK FinDesk — GST, Tax & Multi-Business Suite", page_icon=_app_page_icon, layout="wide", initial_sidebar_state="expanded")

# --- FAST GOOGLE SHEETS CONNECTION & SESSION CACHE (INSTANT SPEED) ---
conn = st.connection("gsheets", type=GSheetsConnection)

sales_cols = [
    "Date", "Invoice_No", "Platform", "Product_Name", "SKU", "Qty",
    "Selling_Price", "GST_Rate", "Taxable_Value", "CGST", "SGST", "IGST", "Total", "Credit_Note_Ref"
]
purch_cols = ["Date", "Bill_No", "Supplier_Name", "Category", "Total_Bill_Amount", "GST_Rate", "Taxable_Amount", "ITC_Claimed"]
cat_cols = ["SKU", "Product_Name", "Buy_Cost", "Packaging_Cost", "Platform_Fee", "Profit_Margin", "Selling_Price", "Suggested_MRP", "GST_Rate", "Net_Weight_g"]
gst_summary_cols = [
    "Month_Key", "Month", "Invoice_Count", "Taxable_Value", "CGST", "SGST", "IGST",
    "Total_GST_Payable", "Total_Invoice_Value", "TDS_Deducted_PDL",
    "Net_Bank_Received", "GST_Pending_PDL", "Filing_Status"
]
profile_cols = ["Full_Name", "Login_ID", "Phone", "Password_Hash", "Photo_B64", "Updated_On"]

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

def fetch_gst_status_map():
    """Reads saved Filing_Status per month from the 'Monthly_GST_Summary' Google Sheet tab."""
    status_map = {}
    try:
        existing = conn.read(worksheet="Monthly_GST_Summary", ttl=0)
        if existing is None or existing.empty or "Filing_Status" not in existing.columns:
            return status_map
        for _, row in existing.iterrows():
            st_val = str(row.get("Filing_Status", "")).strip()
            if not st_val or st_val.lower() in ("nan", "none", "—", "-"):
                continue
            raw_mk = str(row.get("Month_Key", "")).strip()
            raw_ml = str(row.get("Month", "")).strip()
            if raw_mk.upper() == "TOTAL" or raw_ml.lower().startswith("total"):
                continue
            if raw_mk and raw_mk.lower() != "nan":
                status_map[raw_mk] = st_val
                parsed_dt = pd.to_datetime(raw_mk, errors="coerce")
                if pd.notna(parsed_dt):
                    status_map[parsed_dt.strftime("%Y-%m")] = st_val
            if raw_ml and raw_ml.lower() != "nan":
                status_map[raw_ml] = st_val
                parsed_ml = pd.to_datetime(raw_ml, errors="coerce")
                if pd.notna(parsed_ml):
                    status_map[parsed_ml.strftime("%Y-%m")] = st_val
    except Exception:
        pass
    return status_map

def build_monthly_gst_summary(df_sales, status_map=None):
    if df_sales is None or df_sales.empty:
        return pd.DataFrame(columns=gst_summary_cols)

    tmp = df_sales.copy()
    tmp["_dt"] = pd.to_datetime(tmp["Date"], errors="coerce")
    tmp = tmp.dropna(subset=["_dt"])
    if tmp.empty:
        return pd.DataFrame(columns=gst_summary_cols)

    for num_col in ["Taxable_Value", "CGST", "SGST", "IGST", "Total"]:
        tmp[num_col] = pd.to_numeric(tmp[num_col], errors="coerce").fillna(0.0)

    tmp["Month_Key"] = tmp["_dt"].dt.strftime("%Y-%m")
    tmp["Month"] = tmp["_dt"].dt.strftime("%b %Y")

    is_pdl = tmp["Platform"].astype(str).str.contains("PDL|Phonographic", case=False, na=False)
    tmp["TDS_Deducted_PDL"] = tmp.apply(
        lambda r: round(float(r["Taxable_Value"]) * 0.10, 0) if ("PDL" in str(r["Platform"]).upper() or "PHONOGRAPHIC" in str(r["Platform"]).upper()) else 0.0,
        axis=1
    )
    tmp["GST_Pending_PDL"] = tmp["IGST"].where(is_pdl, 0.0)

    grp = tmp.groupby(["Month_Key", "Month"], as_index=False).agg(
        Invoice_Count=("Invoice_No", "count"),
        Taxable_Value=("Taxable_Value", "sum"),
        CGST=("CGST", "sum"),
        SGST=("SGST", "sum"),
        IGST=("IGST", "sum"),
        Total_Invoice_Value=("Total", "sum"),
        TDS_Deducted_PDL=("TDS_Deducted_PDL", "sum"),
        GST_Pending_PDL=("GST_Pending_PDL", "sum"),
    )

    grp["Total_GST_Payable"] = (grp["CGST"] + grp["SGST"] + grp["IGST"]).round(2)
    grp["Net_Bank_Received"] = (grp["Total_Invoice_Value"] - grp["TDS_Deducted_PDL"] - grp["GST_Pending_PDL"]).round(2)

    active_status_map = status_map if status_map is not None else st.session_state.get("gst_status_map", {})
    def _resolve_status(r):
        mk = str(r["Month_Key"]).strip()
        ml = str(r["Month"]).strip()
        val = active_status_map.get(mk) or active_status_map.get(ml) or "Pending"
        val_s = str(val).strip()
        return val_s if val_s and val_s.lower() not in ("nan", "none", "—", "-") else "Pending"

    grp["Filing_Status"] = grp.apply(_resolve_status, axis=1)

    for c in ["Taxable_Value", "CGST", "SGST", "IGST", "Total_GST_Payable", "Total_Invoice_Value", "TDS_Deducted_PDL", "Net_Bank_Received", "GST_Pending_PDL"]:
        grp[c] = grp[c].round(2)

    grp = grp.sort_values("Month_Key", ascending=True).reset_index(drop=True)
    return grp[gst_summary_cols]

def sync_monthly_gst_summary_to_sheet(df_sales, status_overrides=None):
    """Two-way syncs Monthly_GST_Summary between Dashboard and the 'Monthly_GST_Summary' Google Sheet tab."""
    if df_sales is None or df_sales.empty:
        return False, "No sales invoices found to summarize."
    try:
        # Read latest statuses from Google Sheets so manual Sheet edits are always respected
        merged_status_map = fetch_gst_status_map()
        if status_overrides:
            merged_status_map.update(status_overrides)

        summary_df = build_monthly_gst_summary(df_sales, status_map=merged_status_map)
        if summary_df.empty:
            return False, "No sales invoices found to summarize."

        # Append Grand Total row for easy Google Sheets viewing
        tot_row = pd.DataFrame([{
            "Month_Key": "TOTAL",
            "Month": "Total (All Months)",
            "Invoice_Count": int(summary_df["Invoice_Count"].sum()),
            "Taxable_Value": round(summary_df["Taxable_Value"].sum(), 2),
            "CGST": round(summary_df["CGST"].sum(), 2),
            "SGST": round(summary_df["SGST"].sum(), 2),
            "IGST": round(summary_df["IGST"].sum(), 2),
            "Total_GST_Payable": round(summary_df["Total_GST_Payable"].sum(), 2),
            "Total_Invoice_Value": round(summary_df["Total_Invoice_Value"].sum(), 2),
            "TDS_Deducted_PDL": round(summary_df["TDS_Deducted_PDL"].sum(), 2),
            "Net_Bank_Received": round(summary_df["Net_Bank_Received"].sum(), 2),
            "GST_Pending_PDL": round(summary_df["GST_Pending_PDL"].sum(), 2),
            "Filing_Status": "—"
        }])
        out_df = pd.concat([summary_df, tot_row], ignore_index=True)
        conn.update(worksheet="Monthly_GST_Summary", data=out_df)

        # Keep Dashboard session status map in sync immediately
        for _, r in summary_df.iterrows():
            merged_status_map[str(r["Month_Key"]).strip()] = str(r["Filing_Status"]).strip()
            merged_status_map[str(r["Month"]).strip()] = str(r["Filing_Status"]).strip()
        st.session_state.gst_status_map = merged_status_map
        return True, "Monthly_GST_Summary synced to Google Sheets!"
    except Exception as e:
        return False, f"Please create the 'Monthly_GST_Summary' tab in your Google Sheet first. ({e})"

def build_gst_summary_table_html(df_summary):
    """Builds a color-coded, bold HTML table for the Month-Wise GST & Royalty Breakdown card."""
    rows_html = []
    for idx, r in df_summary.iterrows():
        month_txt = html.escape(str(r["Month"]))
        inv_cnt = int(r["Invoice_Count"])
        taxable = float(r["Taxable_Value"])
        igst = float(r["IGST"])
        tot_gst = float(r["Total_GST_Payable"])
        tot_inv = float(r["Total_Invoice_Value"])
        tds_amt = float(r["TDS_Deducted_PDL"])
        net_bank = float(r["Net_Bank_Received"])
        gst_pend = float(r["GST_Pending_PDL"])
        status_raw = str(r.get("Filing_Status", "Pending")).strip()
        status_esc = html.escape(status_raw)
        if "filed" in status_raw.lower():
            status_cell = f'<span class="gst-badge-filed">✓ {status_esc}</span>'
        else:
            status_cell = f'<span class="gst-badge-pending">● {status_esc}</span>'
        row_cls = "gst-row-even" if idx % 2 == 1 else "gst-row-odd"
        rows_html.append(
            f'<tr class="{row_cls}">'
            f'<td class="gst-col-month">{month_txt}</td>'
            f'<td class="gst-col-center"><span class="gst-inv-pill">{inv_cnt}</span></td>'
            f'<td class="gst-col-taxable">₹{taxable:,.2f}</td>'
            f'<td class="gst-col-igst">₹{igst:,.2f}</td>'
            f'<td class="gst-col-totgst">₹{tot_gst:,.2f}</td>'
            f'<td class="gst-col-total">₹{tot_inv:,.2f}</td>'
            f'<td class="gst-col-tds">₹{tds_amt:,.2f}</td>'
            f'<td class="gst-col-net">₹{net_bank:,.2f}</td>'
            f'<td class="gst-col-pend">₹{gst_pend:,.2f}</td>'
            f'<td class="gst-col-center">{status_cell}</td>'
            f'</tr>'
        )

    tot_inv_cnt = int(df_summary["Invoice_Count"].sum())
    tot_taxable = float(df_summary["Taxable_Value"].sum())
    tot_igst = float(df_summary["IGST"].sum())
    tot_gst_sum = float(df_summary["Total_GST_Payable"].sum())
    tot_inv_val = float(df_summary["Total_Invoice_Value"].sum())
    tot_tds = float(df_summary["TDS_Deducted_PDL"].sum())
    tot_net = float(df_summary["Net_Bank_Received"].sum())
    tot_pend = float(df_summary["GST_Pending_PDL"].sum())

    total_row_html = (
        '<tr class="gst-total-row">'
        '<td class="gst-col-month">Total (FY 2026-27)</td>'
        f'<td class="gst-col-center"><span class="gst-inv-pill-total">{tot_inv_cnt}</span></td>'
        f'<td class="gst-col-taxable">₹{tot_taxable:,.2f}</td>'
        f'<td class="gst-col-igst">₹{tot_igst:,.2f}</td>'
        f'<td class="gst-col-totgst">₹{tot_gst_sum:,.2f}</td>'
        f'<td class="gst-col-total">₹{tot_inv_val:,.2f}</td>'
        f'<td class="gst-col-tds">₹{tot_tds:,.2f}</td>'
        f'<td class="gst-col-net-total">₹{tot_net:,.2f}</td>'
        f'<td class="gst-col-pend">₹{tot_pend:,.2f}</td>'
        '<td class="gst-col-center"><span class="gst-dash">—</span></td>'
        '</tr>'
    )

    body_str = "".join(rows_html) + total_row_html
    return (
        '<div class="gst-fancy-wrap">'
        '<div class="gst-fancy-scroll">'
        '<table class="gst-fancy-table">'
        '<thead><tr>'
        '<th style="text-align:left;">Month</th>'
        '<th style="text-align:center;">Invoices</th>'
        '<th style="text-align:right;">Taxable (₹)</th>'
        '<th style="text-align:right;">IGST (₹)</th>'
        '<th style="text-align:right;">Total GST (₹)</th>'
        '<th style="text-align:right;">Total Invoice (₹)</th>'
        '<th style="text-align:right;">PDL TDS 10% (₹)</th>'
        '<th style="text-align:right;">Net Bank (₹)</th>'
        '<th style="text-align:right;">GST Pending PDL (₹)</th>'
        '<th style="text-align:center;">Status</th>'
        '</tr></thead>'
        f'<tbody>{body_str}</tbody>'
        '</table>'
        '</div>'
        '</div>'
    )

def filter_df_by_business(df, selected_biz, kind="sales"):
    """Filters Sales or Purchases DataFrame by selected business name."""
    if df is None or df.empty or not selected_biz or selected_biz == "All Businesses":
        return df.copy() if df is not None else pd.DataFrame()

    biz_l = selected_biz.strip().lower()
    if kind == "sales":
        plat = df["Platform"].astype(str)
        prod = df["Product_Name"].astype(str)
        sku = df["SKU"].astype(str)
        cn = df["Credit_Note_Ref"].astype(str) if "Credit_Note_Ref" in df.columns else pd.Series("", index=df.index)

        has_explicit_biz = cn.str.contains("BIZ:", case=False, na=False)
        explicit_match = cn.str.lower().str.contains(f"biz:{biz_l}", na=False, regex=False)

        is_music_auto = (
            ~has_explicit_biz
            & (
                plat.str.contains("PDL|Phonographic|GK Maina Music", case=False, na=False)
                | sku.str.contains("997332", case=False, na=False)
            )
        )
        is_ecom_auto = (
            ~has_explicit_biz
            & ~is_music_auto
            & plat.str.contains("Meesho|Amazon|Flipkart|GK Collection", case=False, na=False)
        )

        if biz_l == "gk maina music":
            return df[explicit_match | is_music_auto].copy()
        elif biz_l == "gk collection":
            return df[explicit_match | is_ecom_auto].copy()
        else:
            mask = (
                explicit_match
                | (
                    ~has_explicit_biz
                    & (
                        plat.str.lower().str.contains(biz_l, na=False, regex=False)
                        | prod.str.lower().str.contains(biz_l, na=False, regex=False)
                    )
                )
            )
            return df[mask].copy()
    else:
        cat = df["Category"].astype(str)
        supp = df["Supplier_Name"].astype(str)
        is_music_p = (
            cat.str.contains("Rent|Music|Studio|PDL|GK Maina Music", case=False, na=False)
            | supp.str.contains("GK Maina Music|Unregistered", case=False, na=False)
        )
        is_ecom_p = (
            cat.str.contains("Jewellery|Packaging|Courier|Meesho|Amazon|Flipkart|GK Collection", case=False, na=False)
            | supp.str.contains("Jewellery|Meesho|Amazon|Flipkart|GK Collection", case=False, na=False)
        )
        if biz_l == "gk maina music":
            return df[is_music_p].copy()
        elif biz_l == "gk collection":
            return df[is_ecom_p & ~is_music_p].copy()
        else:
            mask = (
                cat.str.lower().str.contains(biz_l, na=False, regex=False)
                | supp.str.lower().str.contains(biz_l, na=False, regex=False)
            )
            return df[mask].copy()

def hash_password(raw_pwd):
    raw_s = str(raw_pwd or "").strip()
    if not raw_s:
        return ""
    return hashlib.sha256(raw_s.encode("utf-8")).hexdigest()

def verify_login_credentials(entered_id, entered_pwd, prof):
    """Verifies Login_ID (case-insensitive) and Password against the Google Sheet Profile record."""
    if not prof:
        return False
    saved_id = str(prof.get("login_id", "")).strip().lower()
    saved_hash = str(prof.get("password_hash", "")).strip()
    in_id = str(entered_id or "").strip().lower()
    in_hash = hash_password(entered_pwd)
    if not saved_id or not saved_hash or not in_id or not in_hash:
        return False
    return hmac.compare_digest(in_id, saved_id) and hmac.compare_digest(in_hash, saved_hash)

def compress_photo_to_b64(raw_bytes):
    """Compresses uploaded profile photo into a compact JPEG base64 string safe for Google Sheets."""
    if not raw_bytes:
        return ""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw_bytes))
        img = img.convert("RGB")
        img.thumbnail((160, 160))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=80, optimize=True)
        return base64.b64encode(out.getvalue()).decode()
    except Exception:
        return base64.b64encode(raw_bytes).decode()

def photo_data_uri(photo_b64):
    if not photo_b64:
        return ""
    mime = "image/jpeg" if str(photo_b64).startswith("/9j/") else "image/png"
    return f"data:{mime};base64,{photo_b64}"

@st.cache_data(show_spinner=False)
def load_brand_logo_uri(logo_path="logo.png"):
    """Loads local logo.png, trims outer whitespace cleanly if Pillow is available, and returns a data URI."""
    if not os.path.exists(logo_path):
        return ""
    try:
        with open(logo_path, "rb") as f:
            raw = f.read()
        try:
            from PIL import Image, ImageChops
            img = Image.open(io.BytesIO(raw)).convert("RGBA")
            bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
            flat = Image.alpha_composite(bg, img).convert("RGB")
            diff = ImageChops.difference(flat, Image.new("RGB", flat.size, (255, 255, 255)))
            diff = diff.point(lambda p: 255 if p > 12 else 0)
            bbox = diff.getbbox()
            if bbox:
                pad = 12
                x0 = max(0, bbox[0] - pad)
                y0 = max(0, bbox[1] - pad)
                x1 = min(flat.width, bbox[2] + pad)
                y1 = min(flat.height, bbox[3] + pad)
                flat = flat.crop((x0, y0, x1, y1))
            out = io.BytesIO()
            flat.save(out, format="PNG", optimize=True)
            b64 = base64.b64encode(out.getvalue()).decode()
            return f"data:image/png;base64,{b64}"
        except Exception:
            b64 = base64.b64encode(raw).decode()
            return f"data:image/png;base64,{b64}"
    except Exception:
        return ""

def default_account_profile():
    return {
        "full_name": "Golap Gogoi",
        "login_id": "gkmainamusic@gmail.com",
        "phone": "7002174148",
        "password_hash": "",
        "photo_b64": "",
        "updated_on": "",
        "synced": False
    }

def fetch_profile_from_sheet():
    """Reads Account Profile (Name, Login ID, Phone, Password Hash, Photo) from Google Sheets 'Profile' tab."""
    prof = default_account_profile()
    try:
        df = conn.read(worksheet="Profile", ttl=0)
        if df is None or df.empty:
            return prof
        df = df.dropna(how="all")
        if df.empty:
            return prof
        row = df.iloc[-1]
        def _clean(val, fallback=""):
            s = str(val).strip()
            return fallback if (not s or s.lower() in ("nan", "none")) else s

        prof["full_name"] = _clean(row.get("Full_Name", ""), prof["full_name"])
        prof["login_id"] = _clean(row.get("Login_ID", ""), prof["login_id"])
        # Handle float-formatted phone numbers from Sheets (e.g. 7002174148.0)
        raw_ph = _clean(row.get("Phone", ""), prof["phone"])
        if raw_ph.endswith(".0") and raw_ph[:-2].isdigit():
            raw_ph = raw_ph[:-2]
        prof["phone"] = raw_ph
        prof["password_hash"] = _clean(row.get("Password_Hash", ""), "")
        prof["photo_b64"] = _clean(row.get("Photo_B64", ""), "")
        prof["updated_on"] = _clean(row.get("Updated_On", ""), "")
        prof["synced"] = True
    except Exception:
        pass
    return prof

def save_profile_to_sheet(prof):
    """Saves Account Profile (Name, Login ID, Phone, SHA-256 Password Hash, Photo) to Google Sheets 'Profile' tab."""
    try:
        photo_str = str(prof.get("photo_b64", "") or "")
        # Google Sheets single-cell character limit is 50,000
        sheet_photo = photo_str if len(photo_str) <= 45000 else ""
        updated_on = str(date.today())
        out_df = pd.DataFrame([{
            "Full_Name": str(prof.get("full_name", "")).strip(),
            "Login_ID": str(prof.get("login_id", "")).strip(),
            "Phone": str(prof.get("phone", "")).strip(),
            "Password_Hash": str(prof.get("password_hash", "")).strip(),
            "Photo_B64": sheet_photo,
            "Updated_On": updated_on
        }], columns=profile_cols)
        conn.update(worksheet="Profile", data=out_df)
        prof["updated_on"] = updated_on
        prof["synced"] = True
        st.session_state.account_profile = prof
        if photo_str and not sheet_photo:
            return True, "Profile (ID & Password) saved to Google Sheets ('Profile' tab)! (Photo kept in session only due to size limit.)"
        return True, "Account Profile (ID, Password & Photo) saved to Google Sheets ('Profile' tab)!"
    except Exception as e:
        return False, f"Please create the 'Profile' tab in your Google Sheet first. ({e})"

if "db_initialized" not in st.session_state:
    st.session_state.sales_df = fetch_sheet_once("Sales", sales_cols)
    st.session_state.purch_df = fetch_sheet_once("Purchases", purch_cols)
    st.session_state.cat_df = fetch_sheet_once("Catalog", cat_cols)
    st.session_state.gst_status_map = fetch_gst_status_map()
    st.session_state.account_profile = fetch_profile_from_sheet()
    st.session_state.db_initialized = True

if "gst_status_map" not in st.session_state:
    st.session_state.gst_status_map = fetch_gst_status_map()

def force_refresh_db():
    st.cache_data.clear()
    st.session_state.sales_df = fetch_sheet_once("Sales", sales_cols)
    st.session_state.purch_df = fetch_sheet_once("Purchases", purch_cols)
    st.session_state.cat_df = fetch_sheet_once("Catalog", cat_cols)
    st.session_state.gst_status_map = fetch_gst_status_map()
    st.session_state.account_profile = fetch_profile_from_sheet()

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
if "account_profile" not in st.session_state:
    st.session_state.account_profile = fetch_profile_from_sheet()
if "is_authenticated" not in st.session_state:
    _init_pwd_hash = str(st.session_state.account_profile.get("password_hash", "")).strip()
    st.session_state.is_authenticated = (not bool(_init_pwd_hash))
if "businesses_profiles" not in st.session_state:
    st.session_state.businesses_profiles = [
        {
            "Name": "GK Maina Music",
            "Type": "Music Label / PDL Royalty",
            "City": "Tinsukia & Guwahati",
            "GSTIN": "18AQRPG5129K1ZD",
            "Address": "127, Panitola FSD Supply, Jerai Chakali Bhoria, Panitola, Tinsukia, Assam - 786183",
            "Branch_Address": "C/o Birendra Kumar Das, Udaynagar, Azara, Guwahati, Kamrup Metropolitan, Assam - 781017",
            "Email": "gkmainamusic@gmail.com",
            "Phone": "7002174148"
        },
        {
            "Name": "GK Collection",
            "Type": "E-Commerce (Meesho / Amazon / Flipkart)",
            "City": "Guwahati",
            "GSTIN": "18AQRPG5129K1ZD",
            "Address": "C/o Birendra Kumar Das, Udaynagar, Azara, Guwahati, Kamrup Metropolitan, Assam - 781017",
            "Branch_Address": "",
            "Email": "gkmainamusic@gmail.com",
            "Phone": "7002174148"
        }
    ]
if "selected_dash_biz" not in st.session_state:
    st.session_state.selected_dash_biz = "All Businesses"
st.session_state.businesses_list = [f"{b['Name']} • {b['City']}" for b in st.session_state.businesses_profiles]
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
if "additional_biz_address" not in st.session_state:
    st.session_state.additional_biz_address = "C/o Birendra Kumar Das, Udaynagar, Azara, Guwahati, Kamrup Metropolitan, Assam - 781017"
if "landlord_name" not in st.session_state:
    st.session_state.landlord_name = "Birendra Kumar Das (S/o Late Nabin Chandra Das)"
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
        {"role": "assistant", "text": "Hello! I am the GK FinDesk AI Assistant. You can ask me about GSTR-1, GSTR-3B, PDL Royalty Invoices, or Rent RCM Self-Invoices."}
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
    .b-gst-strip {
        background: linear-gradient(90deg, #eef2ff 0%, #f5f3ff 65%, #ecfdf5 100%);
        border: 1.5px solid #c7d2fe;
        border-left: 5px solid #4f46e5;
        border-radius: 14px;
        padding: 15px 20px;
        margin: 16px 0 18px 0;
        box-shadow: 0 3px 12px rgba(79, 70, 229, 0.06);
    }
    .gst-strip-pill {
        display: inline-flex;
        align-items: center;
        padding: 5px 12px;
        border-radius: 999px;
        font-size: 12.5px;
        font-weight: 800;
        white-space: nowrap;
        font-variant-numeric: tabular-nums;
    }
    .gst-section-hdr {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 6px 0 4px 0;
    }
    .gst-hdr-icon {
        width: 40px;
        height: 40px;
        border-radius: 11px;
        background: linear-gradient(135deg, #4338ca 0%, #7c3aed 100%);
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 19px;
        box-shadow: 0 4px 12px rgba(79, 70, 229, 0.25);
        flex-shrink: 0;
    }
    .gst-hdr-title {
        font-size: 19.5px;
        font-weight: 800;
        letter-spacing: -0.2px;
        line-height: 1.2;
        background: linear-gradient(90deg, #312e81 0%, #4f46e5 55%, #7c3aed 100%);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        color: #3730a3;
    }
    .gst-hdr-badge {
        background: #eef2ff;
        color: #4338ca;
        border: 1px solid #c7d2fe;
        font-size: 11px;
        font-weight: 800;
        padding: 2px 10px;
        border-radius: 999px;
        letter-spacing: 0.3px;
        text-transform: uppercase;
    }
    .gst-hdr-sub {
        font-size: 12.5px;
        font-weight: 600;
        color: #475569;
        margin-top: 2px;
    }
    .gst-fancy-wrap {
        background: #ffffff;
        border: 1.5px solid #c7d2fe;
        border-radius: 15px;
        overflow: hidden;
        box-shadow: 0 8px 24px rgba(79, 70, 229, 0.09);
        margin: 8px 0 8px 0;
    }
    .gst-fancy-scroll {
        overflow-x: auto;
        width: 100%;
    }
    table.gst-fancy-table {
        width: 100% !important;
        margin: 0 !important;
        border-collapse: collapse !important;
        border: none !important;
        font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif !important;
    }
    table.gst-fancy-table thead {
        background: linear-gradient(90deg, #312e81 0%, #4f46e5 52%, #7c3aed 100%) !important;
    }
    table.gst-fancy-table thead tr {
        background: transparent !important;
        border: none !important;
    }
    table.gst-fancy-table thead th {
        background: transparent !important;
        color: #ffffff !important;
        font-size: 11.5px !important;
        font-weight: 800 !important;
        letter-spacing: 0.45px;
        text-transform: uppercase;
        padding: 14px 14px !important;
        white-space: nowrap;
        border: none !important;
        border-bottom: 2px solid #1e1b4b !important;
    }
    table.gst-fancy-table tbody tr {
        border: none !important;
        border-bottom: 1px solid #e2e8f0 !important;
        transition: background-color 0.15s ease;
    }
    table.gst-fancy-table tbody tr.gst-row-odd { background-color: #ffffff !important; }
    table.gst-fancy-table tbody tr.gst-row-even { background-color: #f8faff !important; }
    table.gst-fancy-table tbody tr:hover { background-color: #eef2ff !important; }
    table.gst-fancy-table tbody td {
        padding: 13px 14px !important;
        font-size: 13.5px !important;
        vertical-align: middle !important;
        white-space: nowrap;
        border: none !important;
        font-variant-numeric: tabular-nums;
    }
    .gst-col-center { text-align: center !important; }
    .gst-col-month { font-weight: 800 !important; color: #312e81 !important; text-align: left !important; }
    .gst-col-taxable { font-weight: 800 !important; color: #0f172a !important; text-align: right !important; }
    .gst-col-igst { font-weight: 700 !important; color: #4338ca !important; text-align: right !important; }
    .gst-col-totgst { font-weight: 800 !important; color: #6d28d9 !important; text-align: right !important; }
    .gst-col-total { font-weight: 800 !important; color: #1d4ed8 !important; text-align: right !important; }
    .gst-col-tds { font-weight: 800 !important; color: #b45309 !important; text-align: right !important; }
    .gst-col-net {
        font-weight: 800 !important;
        color: #047857 !important;
        background-color: rgba(16, 185, 129, 0.08) !important;
        text-align: right !important;
    }
    .gst-col-net-total {
        font-weight: 800 !important;
        color: #065f46 !important;
        background-color: rgba(16, 185, 129, 0.18) !important;
        text-align: right !important;
    }
    .gst-col-pend { font-weight: 800 !important; color: #d97706 !important; text-align: right !important; }
    .gst-inv-pill {
        display: inline-block;
        background: #eef2ff;
        color: #4338ca;
        border: 1px solid #c7d2fe;
        font-weight: 800;
        font-size: 12.5px;
        padding: 3px 11px;
        border-radius: 999px;
    }
    .gst-inv-pill-total {
        display: inline-block;
        background: #4338ca;
        color: #ffffff;
        font-weight: 800;
        font-size: 12.5px;
        padding: 3px 11px;
        border-radius: 999px;
    }
    .gst-badge-pending {
        display: inline-block;
        background: #fef3c7;
        color: #92400e;
        border: 1px solid #fbbf24;
        font-weight: 800;
        font-size: 12px;
        padding: 4px 12px;
        border-radius: 999px;
    }
    .gst-badge-filed {
        display: inline-block;
        background: #dcfce7;
        color: #166534;
        border: 1px solid #4ade80;
        font-weight: 800;
        font-size: 12px;
        padding: 4px 12px;
        border-radius: 999px;
    }
    .gst-dash { color: #64748b; font-weight: 800; }
    table.gst-fancy-table tbody tr.gst-total-row {
        background: linear-gradient(90deg, #e0e7ff 0%, #ede9fe 65%, #d1fae5 100%) !important;
        border-top: 2.5px solid #4f46e5 !important;
        border-bottom: none !important;
    }
    table.gst-fancy-table tbody tr.gst-total-row td {
        font-size: 14px !important;
        font-weight: 800 !important;
        padding: 14px 14px !important;
    }
    .gst-status-bar {
        background: #ffffff;
        border: 1px solid #c7d2fe;
        border-left: 4px solid #10b981;
        border-radius: 12px;
        padding: 10px 16px;
        margin-top: 8px;
        display: flex;
        align-items: center;
        gap: 10px;
    }
    .gst-status-bar-title {
        font-size: 13px;
        font-weight: 800;
        color: #0f172a;
    }
    .gst-status-bar-sub {
        font-size: 11.5px;
        font-weight: 600;
        color: #64748b;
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
        align-items: center;
        margin-bottom: 20px;
    }
    .invoice-card-wrapper {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 16px;
        padding: 26px 30px;
        box-shadow: 0 4px 20px rgba(15, 23, 42, 0.04);
    }
</style>
""", unsafe_allow_html=True)

# --- UNIVERSAL B2C MARKETPLACE PARSER ---
STATE_MAP = {
    "JAMMU AND KASHMIR": "01", "HIMACHAL PRADESH": "02", "PUNJAB": "03", "CHANDIGARH": "04",
    "UTTARAKHAND": "05", "HARYANA": "06", "DELHI": "07", "RAJASTHAN": "08", "UTTAR PRADESH": "09",
    "BIHAR": "10", "SIKKIM": "11", "ARUNACHAL PRADESH": "12", "NAGALAND": "13", "MANIPUR": "14",
    "MIZORAM": "15", "TRIPURA": "16", "MEGHALAYA": "17", "ASSAM": "18", "WEST BENGAL": "19",
    "JHARKHAND": "20", "ODISHA": "21", "CHHATTISGARH": "22", "MADHYA PRADESH": "23",
    "GUJARAT": "24", "MAHARASHTRA": "27", "KARNATAKA": "29", "GOA": "30", "KERALA": "32",
    "TAMIL NADU": "33", "TELANGANA": "36", "ANDHRA PRADESH": "37"
}

@st.cache_data(show_spinner=False)
def read_uploaded_file_bytes(file_bytes, file_name):
    try:
        if file_name.endswith(".csv"):
            return pd.read_csv(io.BytesIO(file_bytes))
        return pd.read_excel(io.BytesIO(file_bytes))
    except Exception:
        return pd.DataFrame()

def parse_uploaded(uploaded_file):
    if uploaded_file is None:
        return pd.DataFrame()
    return read_uploaded_file_bytes(uploaded_file.getvalue(), uploaded_file.name)

def standardize_b2c_df(df, source_name, sign=1):
    if df.empty:
        return pd.DataFrame(columns=["Source", "POS", "GST_Rate", "Taxable_Value"])
    cols = {str(c).lower().strip(): c for c in df.columns}
    state_col = next((cols[k] for k in cols if any(w in k for w in ["end_customer_state", "customer_state", "ship to state", "destination state", "pos", "state", "place of supply"])), None)
    tax_col = next((cols[k] for k in cols if any(w in k for w in ["taxable", "net_taxable", "taxable_value", "taxable amount", "principal", "basic"])), None)
    rate_col = next((cols[k] for k in cols if any(w in k for w in ["gst_rate", "tax_rate", "igst_rate", "rate", "gst %", "gst_pct"])), None)

    out = pd.DataFrame()
    if tax_col:
        out["Taxable_Value"] = pd.to_numeric(df[tax_col], errors="coerce").fillna(0.0) * sign
    else:
        amt_col = next((cols[k] for k in cols if any(w in k for w in ["total", "invoice_value", "selling_price", "amount"])), None)
        out["Taxable_Value"] = (pd.to_numeric(df[amt_col], errors="coerce").fillna(0.0) / 1.03) * sign if amt_col else 0.0

    if rate_col:
        r_vals = pd.to_numeric(df[rate_col], errors="coerce").fillna(3.0)
        out["GST_Rate"] = r_vals.apply(lambda x: round(x * 100, 1) if 0 < x < 1 else x)
    else:
        out["GST_Rate"] = 3.0

    if state_col:
        raw_state = df[state_col].astype(str).str.upper().str.strip()
        out["POS"] = raw_state.apply(lambda val: next((s_code for s_name, s_code in STATE_MAP.items() if s_name in val or val.startswith(s_code)), "18"))
    else:
        out["POS"] = "18"

    out["Source"] = source_name
    return out[["Source", "POS", "GST_Rate", "Taxable_Value"]]

# ==============================================================================
# LOGIN LOCK SCREEN GATE (AUTO-ENABLED WHEN PASSWORD IS SAVED IN 'Profile' TAB)
# ==============================================================================
_active_prof = st.session_state.account_profile
_lock_enabled = bool(str(_active_prof.get("password_hash", "")).strip())
if not _lock_enabled:
    st.session_state.is_authenticated = True

if _lock_enabled and not st.session_state.get("is_authenticated", False):
    st.markdown("""
    <style>
        section[data-testid="stSidebar"],
        button[data-testid="stSidebarCollapsedControl"],
        div[data-testid="collapsedControl"] {
            display: none !important;
        }
        .stApp {
            background: radial-gradient(circle at 15% 20%, #eef2ff 0%, #f4f6fa 48%, #ede9fe 100%) !important;
        }
        .block-container {
            padding-top: 3.2rem !important;
        }
        .login-card-top {
            background: linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%);
            border-radius: 18px 18px 0 0;
            padding: 28px 24px 22px 24px;
            text-align: center;
            color: #ffffff;
            box-shadow: 0 8px 24px rgba(79, 70, 229, 0.22);
            margin-bottom: -16px;
        }
        div[data-testid="stForm"] {
            background: #ffffff !important;
            border: 1.5px solid #c7d2fe !important;
            border-top: none !important;
            border-radius: 0 0 18px 18px !important;
            padding: 24px 26px 22px 26px !important;
            box-shadow: 0 12px 32px rgba(15, 23, 42, 0.08) !important;
        }
        div[data-testid="stFormSubmitButton"] > button {
            background: linear-gradient(90deg, #4f46e5 0%, #7c3aed 100%) !important;
            color: #ffffff !important;
            border: none !important;
            border-radius: 10px !important;
            font-weight: 700 !important;
            padding: 10px 18px !important;
            box-shadow: 0 4px 12px rgba(79, 70, 229, 0.28) !important;
        }
    </style>
    """, unsafe_allow_html=True)

    _, login_col, _ = st.columns([3.0, 4.0, 3.0])
    with login_col:
        _lp_photo = _active_prof.get("photo_b64", "")
        _lp_name = html.escape(str(_active_prof.get("full_name", "") or "User"))
        _lp_avatar = (
            f'<img src="{photo_data_uri(_lp_photo)}" style="width:78px; height:78px; border-radius:50%; object-fit:cover; border:3px solid rgba(255,255,255,0.85); box-shadow:0 4px 14px rgba(0,0,0,0.2); margin-bottom:10px;" />'
            if _lp_photo
            else '<div style="width:74px; height:74px; border-radius:50%; background:rgba(255,255,255,0.2); border:2px solid rgba(255,255,255,0.45); display:inline-flex; align-items:center; justify-content:center; font-size:32px; margin-bottom:10px;">🔐</div>'
        )
        _brand_logo_uri = load_brand_logo_uri("logo.png")
        _login_brand_html = (
            f'<div style="display:inline-block; background:#ffffff; padding:8px 18px; border-radius:14px; box-shadow:0 4px 14px rgba(15,23,42,0.16); margin-bottom:14px;">'
            f'<img src="{_brand_logo_uri}" style="max-height:54px; max-width:210px; display:block;" />'
            f'</div><br>'
            if _brand_logo_uri
            else '<div style="font-size:12px; font-weight:800; letter-spacing:2px; opacity:0.9; margin-bottom:12px;">GK FINDESK • GST &amp; TAX SUITE</div>'
        )
        _login_hdr_html = (
            '<div class="login-card-top">'
            f'{_login_brand_html}'
            f'{_lp_avatar}'
            f'<div style="font-size:21px; font-weight:800; margin-top:2px;">Welcome back, {_lp_name}</div>'
            '<div style="font-size:12.5px; opacity:0.9; margin-top:4px;">Sign in with your Login ID &amp; Password to unlock dashboard</div>'
            '</div>'
        )
        st.markdown(_login_hdr_html, unsafe_allow_html=True)

        with st.form("gkfindesk_login_form", clear_on_submit=False):
            in_login_id = st.text_input("Login ID / Email *", placeholder="Enter your Login ID")
            in_login_pwd = st.text_input("Password / PIN *", type="password", placeholder="Enter your Password")
            submit_login = st.form_submit_button("🔓 Unlock & Login", type="primary", use_container_width=True)

        if submit_login:
            if not in_login_id.strip() or not in_login_pwd.strip():
                st.warning("Please enter both Login ID and Password.")
            elif verify_login_credentials(in_login_id, in_login_pwd, _active_prof):
                st.session_state.is_authenticated = True
                st.rerun()
            else:
                st.error("❌ Invalid Login ID or Password. Please try again.")

        st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)
        lc1, lc2 = st.columns([5.8, 4.2])
        with lc1:
            with st.expander("❓ Forgot Password?"):
                st.caption(
                    "1. Open the **Profile** tab in your Google Sheet (`GK_Collection_DB`).\n\n"
                    "2. Clear (delete) the **`Password_Hash`** cell.\n\n"
                    "3. Click **🔄 Refresh Sheet** on the right — the app will unlock so you can set a new password."
                )
        with lc2:
            if st.button("🔄 Refresh Sheet", key="login_refresh_prof", use_container_width=True):
                st.cache_data.clear()
                st.session_state.account_profile = fetch_profile_from_sheet()
                if not str(st.session_state.account_profile.get("password_hash", "")).strip():
                    st.session_state.is_authenticated = True
                st.rerun()

    st.stop()

# ==============================================================================
# LEFT SIDEBAR NAVIGATION
# ==============================================================================
def nav_btn(label, target_page):
    is_active = (st.session_state.page == target_page)
    if st.button(label, key=f"nav_{target_page}", type="primary" if is_active else "secondary", use_container_width=True):
        st.session_state.page = target_page
        st.rerun()

with st.sidebar:
    _sidebar_logo_uri = load_brand_logo_uri("logo.png")
    if _sidebar_logo_uri:
        st.markdown(
            '<div style="padding: 4px 8px 14px 8px; border-bottom: 1px solid #f1f5f9; margin-bottom: 10px; text-align: center;">'
            f'<img src="{_sidebar_logo_uri}" style="max-width: 185px; max-height: 92px; width: auto; height: auto; display: block; margin: 0 auto;" />'
            '</div>',
            unsafe_allow_html=True
        )
    else:
        st.markdown("""
        <div style="padding: 2px 10px 16px 10px; border-bottom: 1px solid #f1f5f9; margin-bottom: 8px;">
            <div style="font-size: 21px; font-weight: 800; color: #4f46e5; letter-spacing: 0.4px;">GK FinDesk</div>
            <div style="font-size: 9px; font-weight: 700; color: #64748b; letter-spacing: 1.2px;">GST, TAX &amp; BUSINESS SUITE</div>
        </div>
        """, unsafe_allow_html=True)

    nav_btn("⊞  Dashboard", "Dashboard")
    nav_btn("📖  Khata Book", "Khata Book")
    nav_btn("💬  Chat  🔒", "Chat")
    nav_btn("🤝  Connections", "Connections")
    nav_btn("👑  Pricing  Free", "Pricing")

    with st.expander("📈  Sales", expanded=(st.session_state.page in ["Invoices", "Create Invoice", "Upload Invoice", "PDL Tax Invoice"])):
        nav_btn("📄  Invoices", "Invoices")
        nav_btn("➕  Create Invoice", "Create Invoice")
        nav_btn("🎵  PDL Tax Invoice", "PDL Tax Invoice")

    with st.expander("🛒  Purchases", expanded=(st.session_state.page in ["Bills", "Other Expenses", "Rent Self-Invoice"])):
        nav_btn("🧾  Bills", "Bills")
        nav_btn("🏠  Rent Self-Invoice (RCM)", "Rent Self-Invoice")
        nav_btn("💳  Other Expenses", "Other Expenses")

    with st.expander("📑  Filings", expanded=(st.session_state.page in ["GSTR-1 Filing", "GSTR-3B Filing", "Saved Reports"])):
        nav_btn("📄  GSTR-1 Filing", "GSTR-1 Filing")
        nav_btn("📑  GSTR-3B Filing", "GSTR-3B Filing")
        nav_btn("🗂️  Saved Reports", "Saved Reports")

    with st.expander("📊  Reports", expanded=(st.session_state.page in ["Sales Reports", "Tax Reports"])):
        nav_btn("📊  Sales Reports", "Sales Reports")
        nav_btn("📑  Tax Reports", "Tax Reports")

    with st.expander("👥  Parties", expanded=(st.session_state.page in ["Parties"])):
        nav_btn("👥  Customers & Vendors", "Parties")

    with st.expander("📈  Revenue", expanded=(st.session_state.page in ["Revenue - Sources", "Revenue - Reports", "Revenue - AI Summary"])):
        nav_btn("🔌  Sources  🔒", "Revenue - Sources")
        nav_btn("📊  Reports  🔒", "Revenue - Reports")
        nav_btn("✨  AI Summary  🔒", "Revenue - AI Summary")

    with st.expander("💳  Billing", expanded=(st.session_state.page in ["Billing"])):
        nav_btn("💳  Subscription", "Billing")

    st.markdown("<div style='height: 18px;'></div>", unsafe_allow_html=True)
    st.divider()
    nav_btn("👤  Account Profile", "Account Profile")
    nav_btn("🏢  My Businesses", "My Businesses")
    nav_btn("⚙️  Settings", "Settings")
    if _lock_enabled:
        st.markdown("<div style='height: 6px;'></div>", unsafe_allow_html=True)
        if st.button("🔒  Lock / Logout", key="nav_lock_logout", use_container_width=True):
            st.session_state.is_authenticated = False
            st.rerun()

# ==============================================================================
# TOP BAR WITH "+ New v" DROPDOWN
# ==============================================================================
top_c1, top_c2, top_c3 = st.columns([2.2, 4.8, 3])
with top_c1:
    with st.popover("➕ New  ⌄"):
        if st.button("🎵  PDL Royalty Tax Invoice", key="top_pdl", use_container_width=True):
            st.session_state.page = "PDL Tax Invoice"
            st.rerun()
        if st.button("🏠  Rent Self-Invoice (RCM)", key="top_rent", use_container_width=True):
            st.session_state.page = "Rent Self-Invoice"
            st.rerun()
        if st.button("📄  Create invoice", key="top_ci", use_container_width=True):
            st.session_state.page = "Create Invoice"
            st.rerun()
        if st.button("⬆️  Upload invoice", key="top_ui", use_container_width=True):
            st.session_state.page = "Upload Invoice"
            st.rerun()
        if st.button("🧾  Add bill", key="top_ab", use_container_width=True):
            st.session_state.page = "Bills"
            st.rerun()
        if st.button("💳  Add expense", key="top_ae", use_container_width=True):
            st.session_state.page = "Other Expenses"
            st.rerun()
        if st.button("🏪  Add vendor", key="top_av", use_container_width=True):
            st.session_state.khata_mode = "Vendors"
            st.session_state.page = "Khata Book"
            st.rerun()
        if st.button("👤  Add customer", key="top_ac", use_container_width=True):
            st.session_state.khata_mode = "Customers"
            st.session_state.page = "Khata Book"
            st.rerun()

with top_c3:
    active_biz_badge = st.session_state.selected_dash_biz if st.session_state.selected_dash_biz != "All Businesses" else st.session_state.biz_name
    prof_photo_b64 = st.session_state.account_profile.get("photo_b64", "")
    avatar_html = (
        f'<img src="{photo_data_uri(prof_photo_b64)}" style="width:34px; height:34px; border-radius:50%; object-fit:cover; border:2px solid #4f46e5;" />'
        if prof_photo_b64
        else '<span style="font-size:20px;">👤</span>'
    )
    top_right_html = (
        '<div style="display:flex; justify-content:flex-end; align-items:center; gap:14px;">'
        '<span style="font-size:17px; color:#64748b;">🔔</span>'
        '<div class="biz-selector">'
        '<span class="biz-icon">🏢</span>'
        '<div>'
        '<div style="font-size:8.5px; color:#64748b; font-weight:700; text-transform:uppercase;">ACTIVE BUSINESS</div>'
        f'<div style="font-size:12.5px; color:#0f172a; font-weight:700;">{html.escape(str(active_biz_badge))} ⌄</div>'
        '</div>'
        '</div>'
        f'{avatar_html}'
        '</div>'
    )
    st.markdown(top_right_html, unsafe_allow_html=True)

st.markdown("<hr style='margin: 10px 0 18px 0; border-color: #e2e8f0;'>", unsafe_allow_html=True)

home_state_code = st.session_state.user_gstin[:2] if len(st.session_state.user_gstin) >= 2 else "18"
current_page = st.session_state.page

# ==============================================================================
# PAGE: MONTHLY RENT SELF-INVOICE (RCM u/s 31(3)(f)) + PAYMENT VOUCHER (u/s 31(3)(g))
# ==============================================================================
if current_page == "Rent Self-Invoice":
    st.markdown("## 🏠 Monthly Rent Self-Invoice & Payment Voucher (18% GST RCM)")
    st.caption("Generate a combined 2-page PDF (Page 1: RCM Self-Invoice u/s 31(3)(f) + Page 2: Payment Voucher u/s 31(3)(g)) and save directly to Google Sheets (Purchases).")

    with st.container():
        st.markdown('<div class="invoice-card-wrapper">', unsafe_allow_html=True)
        rent_count = len(purch_df[purch_df["Category"].astype(str).str.contains("Rent", case=False, na=False)]) if not purch_df.empty else 0
        default_rcm_no = f"RCM/26-27/{str(rent_count + 1).zfill(3)}"
        default_pv_no = f"PV/26-27/{str(rent_count + 1).zfill(3)}"

        r1, r2, r3, r4 = st.columns(4)
        r_inv_no = r1.text_input("Self-Invoice No. *", value=default_rcm_no)
        r_voucher_no = r2.text_input("Payment Voucher No. *", value=default_pv_no)
        r_inv_date = r3.date_input("Date *", value=date.today())
        r_period = r4.text_input("Rent Month / Period *", value=date.today().strftime("%B %Y"))

        r5, r6, r7 = st.columns(3)
        r_landlord = r5.text_input("Landlord Name (Unregistered) *", value=st.session_state.landlord_name, placeholder="Enter Landlord Name")
        r_rent_amt = r6.number_input("Monthly Room Rent (₹) * (18% RCM)", min_value=0.0, value=1000.00, step=100.0)
        r_elec_amt = r7.number_input("Electricity Bill (₹) (Optional - Exempt)", min_value=0.0, value=0.00, step=50.0)

        r8, r9, r10 = st.columns([4.5, 2.75, 2.75])
        r_landlord_addr = r8.text_input("Rented Premises Address *", value=st.session_state.additional_biz_address)
        r_pay_mode = r9.selectbox("Payment Mode", ["UPI (GPay)", "UPI (PhonePe)", "UPI (Paytm)", "Bank Transfer", "Cash"])
        r_txn_id = r10.text_input("Transaction ID / UTR", value="", placeholder="e.g. 435012345678")

        r_cgst = round(r_rent_amt * 0.09, 2)
        r_sgst = round(r_rent_amt * 0.09, 2)
        r_total_rcm = round(r_cgst + r_sgst, 2)

        sig_file_r = st.file_uploader(
            "✍️ Upload Signature (PNG/JPG) — or keep 'signature.png' in repo",
            type=["png", "jpg", "jpeg"],
            key="rcm_sig_up"
        )
        sig_bytes_r = None
        if sig_file_r is not None:
            sig_bytes_r = sig_file_r.getvalue()
        elif os.path.exists("signature.png"):
            with open("signature.png", "rb") as f:
                sig_bytes_r = f.read()
        sig_b64_r = base64.b64encode(sig_bytes_r).decode() if sig_bytes_r else ""

        st.markdown(f"""
        <div class="b-section-box" style="margin-top:14px; border:1.5px solid #fde68a; background:#fffbeb;">
            <div style="display:grid; grid-template-columns: repeat(4, 1fr); gap:12px;">
                <div><div style="font-size:11.5px; color:#64748b;">Taxable Rent</div><div style="font-size:20px; font-weight:800;">₹{r_rent_amt:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">CGST 9% + SGST 9%</div><div style="font-size:18px; font-weight:800; color:#4f46e5;">₹{r_cgst:,.2f} + ₹{r_sgst:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">RCM Tax Payable to Govt</div><div style="font-size:22px; font-weight:800; color:#b45309;">₹{r_total_rcm:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">ITC Claimable (Table 4A3)</div><div style="font-size:20px; font-weight:800; color:#10b981;">₹{r_total_rcm:,.2f}</div></div>
            </div>
            <div style="font-size:11.5px; color:#78350f; margin-top:8px;">
                <b>GSTR-3B Guide:</b> Report ₹{r_rent_amt:,.2f} (CGST ₹{r_cgst:,.2f}, SGST ₹{r_sgst:,.2f}) in Table 3.1(d), pay ₹{r_total_rcm:,.2f} via GST Challan, and claim ₹{r_total_rcm:,.2f} ITC in Table 4(A)(3). Net Cost = ₹0.
            </div>
        </div>
        """, unsafe_allow_html=True)

        display_landlord = r_landlord.strip() if r_landlord.strip() else "Landlord Name (Enter Above)"
        rent_payload = {
            "inv_no": r_inv_no,
            "voucher_no": r_voucher_no,
            "inv_date": r_inv_date.strftime("%d-%m-%Y"),
            "rent_period": r_period,
            "pay_mode": r_pay_mode,
            "txn_id": r_txn_id.strip(),
            "landlord_name": display_landlord,
            "landlord_addr": r_landlord_addr,
            "buyer_name": st.session_state.biz_name,
            "buyer_addr": st.session_state.biz_address,
            "buyer_gstin": st.session_state.user_gstin,
            "rent_amt": r_rent_amt,
            "elec_amt": r_elec_amt,
            "cgst": r_cgst,
            "sgst": r_sgst,
            "total_rcm": r_total_rcm,
            "sig_bytes": sig_bytes_r,
            "sig_b64": sig_b64_r
        }

        rent_html = build_rent_self_invoice_html(rent_payload)

        rb1, rb2, rb3 = st.columns([3.4, 3.6, 3.0])
        with rb1:
            if st.button("💾 Save Rent & RCM ITC to Google Sheets", type="primary", use_container_width=True):
                if not r_landlord.strip():
                    st.warning("Please enter the Landlord Name before saving.")
                else:
                    txn_note = f" | UTR: {r_txn_id.strip()}" if r_txn_id.strip() else ""
                    new_rent_row = pd.DataFrame([{
                        "Date": str(r_inv_date),
                        "Bill_No": f"{r_inv_no} / {r_voucher_no}",
                        "Supplier_Name": f"{r_landlord.strip()} (Unregistered)",
                        "Category": f"Commercial Rent RCM ({r_period}) [{r_pay_mode}{txn_note}]",
                        "Total_Bill_Amount": round(r_rent_amt + r_elec_amt, 2),
                        "GST_Rate": 18,
                        "Taxable_Amount": r_rent_amt,
                        "ITC_Claimed": r_total_rcm
                    }])
                    updated_p = pd.concat([purch_df, new_rent_row], ignore_index=True)
                    conn.update(worksheet="Purchases", data=updated_p)
                    st.session_state.purch_df = updated_p
                    st.success(f"✅ Saved {r_inv_no} & {r_voucher_no} to Google Sheets (Purchases tab)!")

        with rb2:
            if HAS_REPORTLAB:
                rent_pdf = build_rent_self_invoice_pdf(rent_payload)
                st.download_button(
                    "⬇️ Download Combined PDF (Self-Invoice + Voucher)",
                    data=rent_pdf,
                    file_name=f"{r_inv_no.replace('/', '_')}_RCM_Bundle.pdf",
                    mime="application/pdf",
                    use_container_width=True
                )
            else:
                st.download_button(
                    "⬇️ Download Printable Bundle (HTML)",
                    data=rent_html,
                    file_name=f"{r_inv_no.replace('/', '_')}_RCM_Bundle.html",
                    mime="text/html",
                    use_container_width=True
                )

        with rb3:
            st.download_button(
                "🖨️ Download HTML (Print to PDF)",
                data=rent_html,
                file_name=f"{r_inv_no.replace('/', '_')}_RCM_Bundle.html",
                mime="text/html",
                use_container_width=True
            )

        st.markdown("#### Live Preview (Page 1: RCM Self-Invoice + Page 2: Payment Voucher)")
        st.components.v1.html(rent_html, height=760, scrolling=True)
        st.markdown('</div>', unsafe_allow_html=True)

# ==============================================================================
# PAGE: PDL ROYALTY GST TAX INVOICE (AUTO-SAVES TO GOOGLE SHEETS + PDF/HTML)
# ==============================================================================
elif current_page == "PDL Tax Invoice":
    st.markdown("## 🎵 PDL Royalty GST Tax Invoice")
    st.caption("GK Maina Music → Phonographic Digital Ltd. (Mumbai) | Every invoice auto-saves to Google Sheets (Sales + Monthly_GST_Summary) and is PDF/Print ready.")

    with st.container():
        st.markdown('<div class="invoice-card-wrapper">', unsafe_allow_html=True)
        pdl_count = len(sales_df[sales_df["Platform"].astype(str).str.contains("PDL|Phonographic", case=False, na=False)]) if not sales_df.empty else 0
        default_inv_no = f"GKM/26-27/{str(pdl_count + 1).zfill(3)}"

        c1, c2, c3 = st.columns(3)
        p_inv_no = c1.text_input("Invoice Number *", value=default_inv_no)
        p_inv_date = c2.date_input("Invoice Date *", value=date.today())
        p_cn_ref = c3.text_input("PDL Credit Note Ref No. *", value="PDL-MUM/CN/26-27/49341")

        p_addr_choice = st.selectbox(
            "Seller Address on Invoice *",
            [
                f"Guwahati (Default): {st.session_state.additional_biz_address}",
                f"Tinsukia (Principal): {st.session_state.biz_address}"
            ],
            index=0
        )
        p_seller_addr = st.session_state.additional_biz_address if p_addr_choice.startswith("Guwahati") else st.session_state.biz_address

        c4, c5, c6 = st.columns([4, 2, 2])
        p_desc = c4.text_input("Royalty / Service Description *", value="Spotify Royalty Distribution (Aug 2026)")
        p_sac = c5.text_input("SAC Code *", value="997332")
        p_gst_rate = c6.selectbox("IGST Rate (%)", [18, 12, 5, 0], index=0)

        c7, c8 = st.columns([4, 4])
        p_amount = c7.number_input("Credit Note Royalty Amount (₹) *", min_value=0.0, value=2455.00, step=100.0)
        p_gst_mode = c8.radio(
            "GST Calculation Mode",
            ["Exclusive of GST (+18% IGST extra)", "Inclusive of GST (18% IGST included)"],
            horizontal=True
        )

        if "Exclusive" in p_gst_mode:
            p_taxable = round(p_amount, 2)
            p_igst = round(p_taxable * (p_gst_rate / 100.0), 2)
            p_total = round(p_taxable + p_igst, 2)
        else:
            p_total = round(p_amount, 2)
            p_taxable = round(p_total / (1.0 + (p_gst_rate / 100.0)), 2) if p_gst_rate > 0 else p_total
            p_igst = round(p_total - p_taxable, 2)

        est_tds = round(p_taxable * 0.10, 0)
        est_net_royalty = round(p_taxable - est_tds, 2)

        with st.expander("🏦 Bank Details & Buyer Info (Edit if needed)", expanded=False):
            b1, b2 = st.columns(2)
            buyer_name = b1.text_input("Buyer Name", value="PHONOGRAPHIC DIGITAL LTD. - MUMBAI")
            buyer_gstin = b2.text_input("Buyer GSTIN", value="27AAJCP0626K1Z9")
            b3, b4 = st.columns(2)
            buyer_cin = b3.text_input("Buyer CIN", value="U74999MH2017PLC316341")
            buyer_pos = b4.text_input("Place of Supply", value="Maharashtra (27)")
            buyer_addr = st.text_input("Buyer Address", value="B-503, 5th Floor, VIP Plaza, Veera Estate, Off New Link Road, Andheri (West), Mumbai - 400053, Maharashtra")

            bk1, bk2, bk3, bk4 = st.columns(4)
            bank_acc_name = bk1.text_input("Account Holder", value="Golap Gogoi")
            bank_name = bk2.text_input("Bank Name", value="State Bank of India")
            bank_acc_no = bk3.text_input("Account Number", value="41375665099")
            bank_ifsc = bk4.text_input("IFSC Code", value="SBIN0003776")

        sig_file = st.file_uploader(
            "✍️ Upload Signature (PNG/JPG) — or keep 'signature.png' in your repo",
            type=["png", "jpg", "jpeg"],
            key="pdl_sig_up"
        )
        sig_bytes = None
        if sig_file is not None:
            sig_bytes = sig_file.getvalue()
        elif os.path.exists("signature.png"):
            with open("signature.png", "rb") as f:
                sig_bytes = f.read()
        sig_b64 = base64.b64encode(sig_bytes).decode() if sig_bytes else ""

        st.markdown(f"""
        <div class="b-section-box" style="margin-top:14px; border:1.5px solid #c7d2fe; background:#f8fafc;">
            <div style="display:grid; grid-template-columns: repeat(4, 1fr); gap:12px;">
                <div><div style="font-size:11.5px; color:#64748b;">Taxable Value</div><div style="font-size:20px; font-weight:800;">₹{p_taxable:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">IGST ({p_gst_rate}%) — Pending PDL</div><div style="font-size:20px; font-weight:800; color:#4f46e5;">₹{p_igst:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">Total Invoice Value</div><div style="font-size:22px; font-weight:800; color:#0f766e;">₹{p_total:,.2f}</div></div>
                <div><div style="font-size:11.5px; color:#64748b;">Net Bank Payout (after 10% TDS ₹{est_tds:,.0f})</div><div style="font-size:18px; font-weight:700; color:#334155;">₹{est_net_royalty:,.2f}</div></div>
            </div>
            <div style="font-size:11px; color:#64748b; margin-top:8px;">Note: TDS (10%) is not deducted on the invoice; PDL deducts and deposits it against your PAN during payout. IGST of ₹{p_igst:,.2f} is reimbursed by PDL after GSTR-1 filing.</div>
        </div>
        """, unsafe_allow_html=True)

        inv_payload = {
            "seller_name": st.session_state.biz_name,
            "seller_addr": p_seller_addr,
            "seller_gstin": st.session_state.user_gstin,
            "seller_email": st.session_state.biz_email,
            "seller_phone": st.session_state.biz_phone,
            "buyer_name": buyer_name,
            "buyer_addr": buyer_addr,
            "buyer_gstin": buyer_gstin,
            "buyer_cin": buyer_cin,
            "pos": buyer_pos,
            "inv_no": p_inv_no,
            "inv_date": str(p_inv_date),
            "cn_ref": p_cn_ref,
            "desc": p_desc,
            "sac": p_sac,
            "gst_rate": p_gst_rate,
            "taxable": p_taxable,
            "igst": p_igst,
            "total": p_total,
            "bank_acc_name": bank_acc_name,
            "bank_name": bank_name,
            "bank_acc_no": bank_acc_no or "—",
            "bank_ifsc": bank_ifsc or "—",
            "sig_bytes": sig_bytes,
            "sig_b64": sig_b64
        }

        html_doc = build_pdl_invoice_html(inv_payload)

        btn1, btn2, btn3 = st.columns([3.5, 3.2, 3.3])
        with btn1:
            if st.button("💾 Save Invoice to Google Sheets", type="primary", use_container_width=True):
                new_pdl_row = pd.DataFrame([{
                    "Date": str(p_inv_date),
                    "Invoice_No": p_inv_no,
                    "Platform": "Phonographic Digital Ltd. (PDL)",
                    "Product_Name": p_desc,
                    "SKU": p_sac,
                    "Qty": 1,
                    "Selling_Price": p_total,
                    "GST_Rate": p_gst_rate,
                    "Taxable_Value": p_taxable,
                    "CGST": 0.0,
                    "SGST": 0.0,
                    "IGST": p_igst,
                    "Total": p_total,
                    "Credit_Note_Ref": p_cn_ref
                }])
                updated_s = pd.concat([sales_df, new_pdl_row], ignore_index=True)
                conn.update(worksheet="Sales", data=updated_s)
                st.session_state.sales_df = updated_s
                ok, _ = sync_monthly_gst_summary_to_sheet(updated_s)
                if ok:
                    st.success(f"✅ Invoice {p_inv_no} saved to Google Sheets (Sales + Monthly_GST_Summary)!")
                else:
                    st.success(f"✅ Invoice {p_inv_no} saved to Google Sheets (Sales tab)!")

        with btn2:
            if HAS_REPORTLAB:
                pdf_bytes = build_pdl_invoice_pdf(inv_payload)
                st.download_button(
                    "⬇️ Download PDF Invoice",
                    data=pdf_bytes,
                    file_name=f"Tax_Invoice_{p_inv_no.replace('/', '_')}.pdf",
                    mime="application/pdf",
                    use_container_width=True
                )
            else:
                st.download_button(
                    "⬇️ Download Printable Invoice (HTML)",
                    data=html_doc,
                    file_name=f"Tax_Invoice_{p_inv_no.replace('/', '_')}.html",
                    mime="text/html",
                    use_container_width=True
                )

        with btn3:
            st.download_button(
                "🖨️ Download HTML (Print to PDF)",
                data=html_doc,
                file_name=f"Tax_Invoice_{p_inv_no.replace('/', '_')}.html",
                mime="text/html",
                use_container_width=True
            )

        st.markdown("#### Live Invoice Preview")
        st.components.v1.html(html_doc, height=620, scrolling=True)
        st.markdown('</div>', unsafe_allow_html=True)

# ==============================================================================
# PAGE 1: DASHBOARD (UPDATED WITH ACCURATE GST & PDL PAYOUT BREAKDOWN)
# ==============================================================================
elif current_page == "Dashboard":
    if st.session_state.show_welcome_banner:
        prof = st.session_state.account_profile
        account_done = bool(str(prof.get("full_name", "")).strip() and str(prof.get("login_id", "")).strip())
        biz_count = len(st.session_state.businesses_profiles)
        biz_done = biz_count > 0
        setup_pct = (50 if account_done else 0) + (50 if biz_done else 0)
        bar_color = "#34d399" if setup_pct == 100 else "#ffffff"
        sub_txt = (
            "All setup steps completed — your account & businesses are 100% ready!"
            if setup_pct == 100
            else "Complete both steps below (Account Profile + Business) to reach 100%"
        )
        acc_status_txt = "Done" if account_done else "Pending"
        biz_status_txt = f"Done ({biz_count})" if biz_done else "Pending"

        welcome_html = (
            '<div class="welcome-banner">'
            '<div style="display:flex; justify-content:space-between; align-items:center;">'
            '<div>'
            '<div style="font-size:18px; font-weight:800;">Welcome to GK FinDesk!</div>'
            f'<div style="font-size:12.5px; opacity:0.92; margin-top:2px;">{sub_txt}</div>'
            '</div>'
            f'<div style="font-size:14px; font-weight:800; background:rgba(255,255,255,0.2); padding:4px 12px; border-radius:999px;">{setup_pct}%</div>'
            '</div>'
            '<div style="width:100%; background:rgba(255,255,255,0.25); height:8px; border-radius:8px; margin:12px 0 14px 0; overflow:hidden;">'
            f'<div style="width:{setup_pct}%; background:{bar_color}; height:100%; border-radius:8px; transition:width 0.3s ease;"></div>'
            '</div>'
            '<div style="display:grid; grid-template-columns: 1fr 1fr; gap:12px;">'
            f'<div class="welcome-step"><span>{"✔" if account_done else "○"} Create your account (Profile, Photo, ID &amp; Password)</span><span style="opacity:0.95;">{acc_status_txt}</span></div>'
            f'<div class="welcome-step"><span>{"✔" if biz_done else "○"} Add your business ({biz_count} active)</span><span style="opacity:0.95;">{biz_status_txt}</span></div>'
            '</div>'
            '</div>'
        )
        st.markdown(welcome_html, unsafe_allow_html=True)

        # Interactive step buttons for Account Profile + Business Manager + Quick Actions
        st_b1, st_b2 = st.columns(2)
        with st_b1:
            acc_btn_lbl = "👤 Create / Edit Your Account (Photo, ID & Password) — ✔ Done" if account_done else "👤 Setup Your Account (Photo, ID & Password)"
            if st.button(acc_btn_lbl, key="wb_acc_btn", use_container_width=True):
                st.session_state.page = "Account Profile"
                st.rerun()
        with st_b2:
            biz_btn_lbl = f"🏢 Add / Manage Your Business ({biz_count} Added) — ✔ Done" if biz_done else "🏢 Add Your First Business"
            if st.button(biz_btn_lbl, key="wb_biz_btn", use_container_width=True):
                st.session_state.page = "My Businesses"
                st.rerun()

        wb1, wb2, wb3, wb4 = st.columns([3, 3, 3, 1])
        with wb1:
            if st.button("🎵 Start: Create PDL Tax Invoice", use_container_width=True):
                st.session_state.page = "PDL Tax Invoice"
                st.rerun()
        with wb2:
            if st.button("🏠 Start: Rent Self-Invoice (RCM)", use_container_width=True):
                st.session_state.page = "Rent Self-Invoice"
                st.rerun()
        with wb3:
            if st.button("⚙️ Start: Complete business profile", use_container_width=True):
                st.session_state.page = "Settings"
                st.rerun()
        with wb4:
            if st.button("✖ Hide", use_container_width=True):
                st.session_state.show_welcome_banner = False
                st.rerun()
    else:
        _, show_b_col = st.columns([8.5, 1.5])
        with show_b_col:
            if st.button("✨ Show Setup", use_container_width=True, key="show_wb_btn"):
                st.session_state.show_welcome_banner = True
                st.rerun()

    biz_filter_options = ["All Businesses"] + [b["Name"] for b in st.session_state.businesses_profiles]
    if st.session_state.selected_dash_biz not in biz_filter_options:
        st.session_state.selected_dash_biz = "All Businesses"

    fh1, fh2 = st.columns([4.8, 5.2])
    with fh1:
        st.markdown("### Financial overview")
        st.caption(f"Showing: **{st.session_state.selected_dash_biz}** • Real-time GST liability & payout breakdown")
    with fh2:
        fc1, fc2, fc3, fc4 = st.columns([3.1, 2.5, 2.4, 2.0])
        chosen_biz = fc1.selectbox(
            "Biz",
            biz_filter_options,
            index=biz_filter_options.index(st.session_state.selected_dash_biz),
            label_visibility="collapsed",
            key="dash_biz_filter_sel"
        )
        if chosen_biz != st.session_state.selected_dash_biz:
            st.session_state.selected_dash_biz = chosen_biz
            st.rerun()
        if fc2.button("🏢 My Businesses", use_container_width=True, key="dash_my_biz_btn"):
            st.session_state.page = "My Businesses"
            st.rerun()
        dash_period = fc3.selectbox("Period", ["All Time", "This Month", "Last Month"], index=0, label_visibility="collapsed")
        if fc4.button("🔄 Refresh", use_container_width=True):
            force_refresh_db()
            st.rerun()

    # Filter sales & purchases by selected Business first
    biz_sales_df = filter_df_by_business(sales_df, st.session_state.selected_dash_biz, kind="sales")
    biz_purch_df = filter_df_by_business(purch_df, st.session_state.selected_dash_biz, kind="purchases")

    # Then filter by selected period for top cards & cashflow
    filtered_sales = biz_sales_df.copy()
    if not filtered_sales.empty and dash_period != "All Time":
        dt_s = pd.to_datetime(filtered_sales["Date"], errors="coerce")
        today_dt = date.today()
        if dash_period == "This Month":
            target_ym = today_dt.strftime("%Y-%m")
            filtered_sales = filtered_sales[dt_s.dt.strftime("%Y-%m") == target_ym]
        elif dash_period == "Last Month":
            prev_month = (pd.Timestamp(today_dt) - pd.DateOffset(months=1)).strftime("%Y-%m")
            filtered_sales = filtered_sales[dt_s.dt.strftime("%Y-%m") == prev_month]

    # Accurate GST + TDS + Net Bank Calculations (filtered by selected business)
    monthly_gst_df = build_monthly_gst_summary(filtered_sales)
    full_monthly_gst_df = build_monthly_gst_summary(biz_sales_df)

    total_invoiced = float(monthly_gst_df["Total_Invoice_Value"].sum()) if not monthly_gst_df.empty else 0.0
    total_taxable = float(monthly_gst_df["Taxable_Value"].sum()) if not monthly_gst_df.empty else 0.0
    total_gst_payable = float(monthly_gst_df["Total_GST_Payable"].sum()) if not monthly_gst_df.empty else 0.0
    total_tds_deducted = float(monthly_gst_df["TDS_Deducted_PDL"].sum()) if not monthly_gst_df.empty else 0.0
    gst_pending_pdl = float(monthly_gst_df["GST_Pending_PDL"].sum()) if not monthly_gst_df.empty else 0.0
    net_bank_received = float(monthly_gst_df["Net_Bank_Received"].sum()) if not monthly_gst_df.empty else 0.0
    total_expenses = pd.to_numeric(biz_purch_df["Total_Bill_Amount"], errors="coerce").sum() if not biz_purch_df.empty else 0.0
    closing_bal = net_bank_received - total_expenses

    m1, m2, m3, m4, m5 = st.columns(5)
    with m1:
        st.markdown(f"""
        <div class="b-metric-card">
            <div style="display:flex; justify-content:space-between; color:#64748b; font-size:12px; font-weight:600;"><span>Total invoiced</span><span>📄</span></div>
            <div style="font-size:23px; font-weight:800; margin:8px 0;">₹{total_invoiced:,.2f}</div>
            <div style="font-size:11px; color:#4f46e5; font-weight:600;">Taxable: ₹{total_taxable:,.2f}</div>
        </div>
        """, unsafe_allow_html=True)
    with m2:
        st.markdown(f"""
        <div class="b-metric-card">
            <div style="display:flex; justify-content:space-between; color:#64748b; font-size:12px; font-weight:600;"><span>Net bank received</span><span style="color:#10b981;">₹</span></div>
            <div style="font-size:23px; font-weight:800; color:#0f766e; margin:8px 0;">₹{net_bank_received:,.2f}</div>
            <div style="font-size:11px; color:#64748b; font-weight:600;">After 10% TDS: ₹{total_tds_deducted:,.2f}</div>
        </div>
        """, unsafe_allow_html=True)
    with m3:
        st.markdown(f"""
        <div class="b-metric-card">
            <div style="display:flex; justify-content:space-between; color:#64748b; font-size:12px; font-weight:600;"><span>GST pending (PDL)</span><span>🕒</span></div>
            <div style="font-size:23px; font-weight:800; color:#d97706; margin:8px 0;">₹{gst_pending_pdl:,.2f}</div>
            <div style="font-size:11px; color:#d97706; font-weight:600;">Due after GSTR-1 filing</div>
        </div>
        """, unsafe_allow_html=True)
    with m4:
        st.markdown(f"""
        <div class="b-metric-card">
            <div style="display:flex; justify-content:space-between; color:#64748b; font-size:12px; font-weight:600;"><span>Output GST payable</span><span>🏛️</span></div>
            <div style="font-size:23px; font-weight:800; color:#4f46e5; margin:8px 0;">₹{total_gst_payable:,.2f}</div>
            <div style="font-size:11px; color:#4f46e5; font-weight:600;">GSTR-3B tax liability</div>
        </div>
        """, unsafe_allow_html=True)
    with m5:
        st.markdown(f"""
        <div class="b-metric-card">
            <div style="display:flex; justify-content:space-between; color:#64748b; font-size:12px; font-weight:600;"><span>Total expenses</span><span>🧾</span></div>
            <div style="font-size:23px; font-weight:800; margin:8px 0;">₹{total_expenses:,.2f}</div>
            <div style="font-size:11px; color:#64748b; font-weight:600;">TDS Asset: ₹{total_tds_deducted:,.2f}</div>
        </div>
        """, unsafe_allow_html=True)

    # --- MONTHLY GST SUMMARY SECTION (GSTR-1 & GSTR-3B READY) ---
    strip_html = (
        '<div class="b-gst-strip">'
        '<div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">'
        '<div>'
        '<div style="font-size:15.5px; font-weight:800; color:#1e1b4b;">📊 Monthly GST Filing Summary (GSTR-1 &amp; GSTR-3B Ready)</div>'
        '<div style="font-size:12px; font-weight:600; color:#4338ca; margin-top:2px;">Auto-calculated from Google Sheets (Sales tab) — Taxable Value, IGST/CGST/SGST, 10% PDL TDS &amp; Net Bank Payout</div>'
        '</div>'
        '<div style="display:flex; flex-wrap:wrap; gap:8px;">'
        f'<span class="gst-strip-pill" style="background:#f1f5f9; color:#0f172a; border:1px solid #cbd5e1;">Taxable: ₹{total_taxable:,.2f}</span>'
        f'<span class="gst-strip-pill" style="background:#eef2ff; color:#4338ca; border:1px solid #c7d2fe;">GST Payable: ₹{total_gst_payable:,.2f}</span>'
        f'<span class="gst-strip-pill" style="background:#fef3c7; color:#b45309; border:1px solid #fcd34d;">PDL TDS (10%): ₹{total_tds_deducted:,.2f}</span>'
        f'<span class="gst-strip-pill" style="background:#dcfce7; color:#047857; border:1px solid #86efac;">Bank Net: ₹{net_bank_received:,.2f}</span>'
        '</div></div></div>'
    )
    st.markdown(strip_html, unsafe_allow_html=True)

    gst_h1, gst_h2 = st.columns([7.2, 2.8])
    with gst_h1:
        months_badge = f"{len(full_monthly_gst_df)} Month{'s' if len(full_monthly_gst_df) != 1 else ''}" if not full_monthly_gst_df.empty else "No Data"
        hdr_html = (
            '<div class="gst-section-hdr">'
            '<div class="gst-hdr-icon">📅</div>'
            '<div>'
            '<div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">'
            '<span class="gst-hdr-title">Month-Wise GST &amp; Royalty Breakdown</span>'
            f'<span class="gst-hdr-badge">{months_badge}</span>'
            '</div>'
            '<div class="gst-hdr-sub">Live monthly summary of invoices, GST payable, 10% PDL TDS &amp; net bank payout</div>'
            '</div></div>'
        )
        st.markdown(hdr_html, unsafe_allow_html=True)
    with gst_h2:
        st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)
        if st.button("🔄 Sync Summary to Google Sheets", type="primary", use_container_width=True, key="sync_gst_sum_btn"):
            ok, msg = sync_monthly_gst_summary_to_sheet(sales_df)
            st.session_state.gst_flash_msg = ("success" if ok else "warning", msg)
            st.rerun()

    flash_msg = st.session_state.pop("gst_flash_msg", None)
    if flash_msg:
        if flash_msg[0] == "success":
            st.success(f"✅ {flash_msg[1]}")
        else:
            st.warning(f"⚠️ {flash_msg[1]}")

    if not full_monthly_gst_df.empty:
        st.markdown(build_gst_summary_table_html(full_monthly_gst_df), unsafe_allow_html=True)

        # Direct Dashboard control to update Filing Status (Pending <-> Filed) and auto-sync to Google Sheets
        st.markdown('<div style="height:6px;"></div>', unsafe_allow_html=True)
        st_c1, st_c2, st_c3, st_c4 = st.columns([3.8, 2.2, 2.0, 2.0])
        with st_c1:
            st.markdown(
                '<div class="gst-status-bar">'
                '<span style="font-size:18px;">✅</span>'
                '<div>'
                '<div class="gst-status-bar-title">Update GST Filing Status</div>'
                '<div class="gst-status-bar-sub">Select Filed or Pending here to auto-update your Google Sheet</div>'
                '</div></div>',
                unsafe_allow_html=True
            )
        month_records = full_monthly_gst_df[["Month_Key", "Month", "Filing_Status"]].to_dict("records")
        month_labels = [r["Month"] for r in month_records]
        default_m_idx = next((i for i, r in enumerate(month_records) if "filed" not in str(r["Filing_Status"]).lower()), len(month_records) - 1)
        with st_c2:
            sel_m_label = st.selectbox("Select Month", month_labels, index=default_m_idx, key="dash_gst_month_sel")
        sel_rec = next(r for r in month_records if r["Month"] == sel_m_label)
        sel_m_key = str(sel_rec["Month_Key"]).strip()
        cur_m_status = str(sel_rec["Filing_Status"]).strip()
        cur_status_idx = 1 if "filed" in cur_m_status.lower() else 0
        with st_c3:
            sel_new_status = st.selectbox("Filing Status", ["Pending", "Filed"], index=cur_status_idx, key=f"dash_gst_stat_{sel_m_key}")
        with st_c4:
            st.markdown('<div style="height:28px;"></div>', unsafe_allow_html=True)
            if st.button("💾 Save Status", type="primary", use_container_width=True, key="dash_gst_save_stat_btn"):
                ok, msg = sync_monthly_gst_summary_to_sheet(
                    sales_df,
                    status_overrides={sel_m_key: sel_new_status, sel_m_label: sel_new_status}
                )
                if ok:
                    st.session_state.gst_flash_msg = ("success", f"{sel_m_label} status updated to '{sel_new_status}' on both Dashboard and Google Sheets!")
                else:
                    st.session_state.gst_flash_msg = ("warning", msg)
                st.rerun()
    else:
        st.info(f"No invoices recorded yet for **{st.session_state.selected_dash_biz}**. Create an invoice or switch the business dropdown to **All Businesses**.")

    st.markdown("<br>", unsafe_allow_html=True)

    cf_col, ins_col = st.columns([6, 4])
    with cf_col:
        st.markdown(f"""
        <div class="b-section-box">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <div>
                    <div style="font-size:15px; font-weight:700;">Cash flow overview</div>
                    <div style="font-size:12px; color:#64748b;">Real bank cash in (after TDS &amp; pending GST), money out and current balance</div>
                </div>
                <span style="background:#f1f5f9; color:#475569; font-size:11px; padding:4px 10px; border-radius:8px; font-weight:600;">{dash_period}</span>
            </div>
            <div style="display:flex; justify-content:space-between; font-size:11.5px; color:#64748b; margin-top:18px;">
                <span style="color:#10b981; font-weight:600;">Opening balance ₹0</span>
                <span>Closing balance ₹{closing_bal:,.2f}</span>
            </div>
            <div style="width:100%; background:#f1f5f9; height:24px; border-radius:8px; margin:8px 0 12px 0; overflow:hidden; display:flex;">
                <div style="width:20%; background:#10b981; height:100%;"></div>
            </div>
            <div style="font-size:11px; color:#64748b; margin-bottom:18px;">
                ● Opening &nbsp;&nbsp; ● Net bank in (after TDS) &nbsp;&nbsp; ● Money out (expenses &amp; bills) &nbsp;&nbsp; ● Closing
            </div>
            <hr style="border-color:#f1f5f9; margin:12px 0;">
            <div style="display:grid; grid-template-columns: repeat(4, 1fr); gap:10px; padding-top:4px;">
                <div><div style="font-size:11px; color:#64748b;">Opening balance</div><div style="font-size:15px; font-weight:800;">₹0.00</div></div>
                <div><div style="font-size:11px; color:#64748b;">Net bank in</div><div style="font-size:15px; font-weight:800; color:#2563eb;">₹{net_bank_received:,.2f}</div></div>
                <div><div style="font-size:11px; color:#64748b;">Money out</div><div style="font-size:15px; font-weight:800; color:#d97706;">₹{total_expenses:,.2f}</div></div>
                <div><div style="font-size:11px; color:#64748b;">Closing balance</div><div style="font-size:15px; font-weight:800; color:#10b981;">₹{closing_bal:,.2f}</div></div>
            </div>
        </div>
        """, unsafe_allow_html=True)

    with ins_col:
        st.markdown(f"""
        <div class="b-section-box">
            <div style="font-size:15px; font-weight:700;">Invoice &amp; billing insights</div>
            <div style="font-size:12px; color:#64748b; margin-bottom:14px;">High-level payment behavior and GST reimbursement tracker</div>
            <div style="display:grid; grid-template-columns: 1fr 1fr; gap:12px; margin-bottom:14px;">
                <div style="border:1px solid #e2e8f0; border-radius:10px; padding:12px;">
                    <div style="display:flex; justify-content:space-between; font-size:11px; color:#64748b;"><span>Bank vs GST Pending</span><span>{len(filtered_sales)} inv</span></div>
                    <div style="display:flex; justify-content:space-between; margin-top:12px; font-size:11.5px; font-weight:700;">
                        <span style="color:#10b981;">₹{net_bank_received:,.2f} bank</span>
                        <span style="color:#d97706; background:#fef3c7; padding:1px 6px; border-radius:4px;">₹{gst_pending_pdl:,.2f} GST</span>
                    </div>
                </div>
                <div style="border:1px solid #e2e8f0; border-radius:10px; padding:12px;">
                    <div style="font-size:11px; color:#64748b;">Top clients</div>
                    <div style="font-size:12px; color:#334155; font-weight:600; margin-top:10px;">{", ".join(filtered_sales["Platform"].dropna().astype(str).unique()[:2]) if not filtered_sales.empty else "No clients yet"}</div>
                </div>
            </div>
            <div style="border-top:1px solid #f1f5f9; padding-top:12px; display:flex; justify-content:space-between; font-size:12px;">
                <div><b>Pending GST from PDL</b><div style="color:#d97706; font-weight:700; font-size:12px; margin-top:4px;">₹{gst_pending_pdl:,.2f} (Reimbursed after GSTR-1)</div></div>
                <div style="color:#64748b; font-size:11.5px;">TDS Credit: ₹{total_tds_deducted:,.2f}</div>
            </div>
        </div>
        """, unsafe_allow_html=True)

# ==============================================================================
# PAGE 2: CREATE INVOICE & UPLOAD INVOICE
# ==============================================================================
elif current_page in ["Create Invoice", "Upload Invoice"]:
    spacer_l, inv_card_col, spacer_r = st.columns([0.5, 9, 0.5])
    with inv_card_col:
        st.markdown('<div class="invoice-card-wrapper">', unsafe_allow_html=True)
        tab_ci, tab_ui = st.tabs(["Create Invoice", "Upload Invoice"])

        with tab_ci:
            st.markdown("""
            <div class="restore-banner">
                <span>🕒 Restored your unsaved changes. Re-attach any logo or signature image you had just chosen. <u>Discard and start fresh</u></span>
                <span>✕</span>
            </div>
            <div style="text-align:center; margin-bottom:22px;">
                <span style="font-size:23px; font-weight:800; color:#6d28d9; border-bottom:3px solid #6d28d9; padding-bottom:6px;">Create Invoice</span>
            </div>
            """, unsafe_allow_html=True)

            r1c1, r1c2, r1c3, r1c4 = st.columns([3, 2.5, 2.5, 2])
            inv_no_val = r1c1.text_input("Invoice No. (Auto if blank)", value=f"GKM/26-27/{str(len(sales_df)+1).zfill(3)}")
            inv_date_val = r1c2.date_input("Invoice Date *", date.today())
            due_date_val = r1c3.date_input("Due Date", date.today())
            with r1c4:
                st.file_uploader("🖼️ Add Business Logo", type=["png", "jpg", "jpeg"], key="inv_logo")

            r2c1, r2c2, r2c3 = st.columns([3, 3, 4])
            inv_status = r2c1.selectbox("Status", ["Pending", "Paid", "Overdue"])
            inv_pay_method = r2c2.selectbox("Payment Method", ["Bank Transfer", "UPI", "Cash", "PDL / Meesho Settlement"])
            tax_type_choice = r2c3.selectbox("Tax Type", ["Intra-State (CGST + SGST)", "Inter-State (IGST)"])

            st.markdown("<hr style='margin:16px 0; border-color:#f1f5f9;'>", unsafe_allow_html=True)

            bb_col, bt_col = st.columns(2)
            with bb_col:
                st.markdown('<div class="b-section-box" style="padding:14px 18px;"><b>Billed By</b>', unsafe_allow_html=True)
                b_by1, b_by2 = st.columns([7, 3])
                selected_billed_by = b_by1.selectbox("Select Business", st.session_state.businesses_list, label_visibility="collapsed")
                with b_by2:
                    with st.popover("➕ ADD NEW", use_container_width=True):
                        new_b_name = st.text_input("New Business Name", "LumiAssam")
                        new_b_city = st.text_input("City", "Guwahati")
                        if st.button("Save Business"):
                            if new_b_name.strip():
                                st.session_state.businesses_profiles.append({
                                    "Name": new_b_name.strip(),
                                    "Type": "General / E-Commerce",
                                    "City": new_b_city.strip() or "Assam",
                                    "GSTIN": st.session_state.user_gstin,
                                    "Address": st.session_state.additional_biz_address,
                                    "Branch_Address": "",
                                    "Email": st.session_state.biz_email,
                                    "Phone": st.session_state.biz_phone
                                })
                                st.rerun()
                st.markdown('</div>', unsafe_allow_html=True)

            with bt_col:
                st.markdown('<div class="b-section-box" style="padding:14px 18px;"><b>Billed To</b>', unsafe_allow_html=True)
                b_to1, b_to2 = st.columns([7, 3])
                party_names = [p["Name"] for p in st.session_state.parties_list] + ["Meesho B2C Customer", "Amazon B2C Customer", "Flipkart B2C Customer"]
                selected_billed_to = b_to1.selectbox("Select Vendor/Customer", party_names, label_visibility="collapsed")
                with b_to2:
                    with st.popover("➕ Add New", use_container_width=True):
                        new_c_name = st.text_input("Customer / Vendor Name")
                        if st.button("Save Party"):
                            if new_c_name:
                                st.session_state.parties_list.append({"Name": new_c_name, "Type": "Customer", "Phone": "", "GSTIN": "Unregistered", "Balance": 0.0, "Due_Date": str(date.today())})
                                st.rerun()
                st.markdown('</div>', unsafe_allow_html=True)

            add_ship_chk = st.checkbox("Add Shipping Details")
            if add_ship_chk:
                sh1, sh2, sh3 = st.columns(3)
                sh1.text_input("Shipping Address", st.session_state.additional_biz_address)
                sh2.text_input("State / POS", "18 - Assam")
                sh3.text_input("Courier / Tracking ID")

            st.markdown("<br>", unsafe_allow_html=True)

            lh1, lh2 = st.columns([8, 2])
            with lh1:
                st.markdown(f"**Invoice Line Items** <span class='pill-b2c'>{len(st.session_state.inv_line_items)} Item</span>", unsafe_allow_html=True)
                st.caption("Set product name, HSN/SAC, MRP and discount %. Taxable value and totals compute in real-time.")
            with lh2:
                if st.button("➕ Add Product", type="primary", use_container_width=True):
                    st.session_state.inv_line_items.append({"title": "", "hsn": "7117", "qty": 1, "mrp": 199.0, "disc": 0.0, "gst": 3, "batch": ""})
                    st.rerun()

            sub_total_taxable = 0.0
            total_gst_amt = 0.0
            grand_total_amt = 0.0
            first_item_title = "Item"
            first_item_hsn = "7117"
            total_qty_sum = 0
            first_gst_rate = 3

            for idx, item in enumerate(st.session_state.inv_line_items):
                ic1, ic2, ic3, ic4, ic5, ic6, ic7, ic8 = st.columns([3, 1.3, 1, 1.4, 1.2, 1.4, 1.2, 1.5])
                p_title = ic1.text_input("PRODUCT / SERVICE *", value=item["title"], placeholder="Enter title...", key=f"it_t_{idx}")
                p_hsn = ic2.text_input("HSN / SAC *", value=item["hsn"], placeholder="4/6/8 digit", key=f"it_h_{idx}")
                p_qty = ic3.number_input("QTY *", min_value=1, value=int(item["qty"]), key=f"it_q_{idx}")
                p_mrp = ic4.number_input("MRP (₹) *", min_value=0.0, value=float(item["mrp"]), step=10.0, key=f"it_m_{idx}")
                p_disc = ic5.number_input("DISC (%)", min_value=0.0, max_value=100.0, value=float(item["disc"]), step=1.0, key=f"it_d_{idx}")
                p_gst = ic7.selectbox("GST (%)", [0, 3, 5, 12, 18, 28], index=1, key=f"it_g_{idx}")

                with ic1:
                    with st.expander("⌄ + Add batch / exp / details"):
                        st.text_input("Batch / Expiry / SKU Notes", key=f"it_b_{idx}")

                eff_price = p_qty * p_mrp * (1.0 - (p_disc / 100.0))
                line_taxable = round(eff_price / (1.0 + (p_gst / 100.0)), 2) if p_gst > 0 else round(eff_price, 2)
                line_gst = round(eff_price - line_taxable, 2)
                line_total = round(eff_price, 2)

                ic6.markdown(f"<div style='padding-top:28px; font-weight:700; font-size:13px;'>₹{line_taxable:,.2f}</div>", unsafe_allow_html=True)
                ic8.markdown(f"<div style='padding-top:28px; font-weight:800; color:#4f46e5; font-size:14px;'>₹{line_total:,.2f}</div>", unsafe_allow_html=True)

                sub_total_taxable += line_taxable
                total_gst_amt += line_gst
                grand_total_amt += line_total
                total_qty_sum += p_qty
                if idx == 0 and p_title:
                    first_item_title = p_title
                    first_item_hsn = p_hsn
                    first_gst_rate = p_gst

            if st.button("➕ Add Another Product"):
                st.session_state.inv_line_items.append({"title": "", "hsn": "7117", "qty": 1, "mrp": 0.0, "disc": 0.0, "gst": 3, "batch": ""})
                st.rerun()

            sum_l, sum_r = st.columns([5.2, 4.8])
            with sum_r:
                ex1, ex2, ex3 = st.columns(3)
                add_disc_val = ex1.number_input("Add Discount", min_value=0.0, value=0.0, step=10.0)
                add_chg_val = ex2.number_input("Additional Charges", min_value=0.0, value=0.0, step=10.0)
                add_shp_val = ex3.number_input("Shipping Charges", min_value=0.0, value=0.0, step=10.0)

                final_grand_total = max(0.0, grand_total_amt - add_disc_val + add_chg_val + add_shp_val)

                st.markdown(f"""
                <div class="b-section-box" style="margin-top:12px; border:1.5px solid #e0e7ff;">
                    <div style="font-size:14px; font-weight:800; color:#1e293b;">🧾 Invoice Summary</div>
                    <div style="font-size:11px; color:#64748b; margin-bottom:12px;">Amounts calculated with applicable GST</div>
                    <div style="display:flex; justify-content:space-between; font-size:13px; margin-bottom:8px;">
                        <span>Sub Total (Taxable Value):</span><b>₹{sub_total_taxable:,.2f}</b>
                    </div>
                    <div style="display:flex; justify-content:space-between; font-size:13px; margin-bottom:8px;">
                        <span>Total GST ({tax_type_choice}):</span><b>₹{total_gst_amt:,.2f}</b>
                    </div>
                    <hr style="margin:10px 0;">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <div><div style="font-size:14px; font-weight:800;">Total Amount:</div><div style="font-size:10.5px; color:#64748b;">All taxes &amp; charges included</div></div>
                        <div style="font-size:22px; font-weight:800; color:#4f46e5;">₹{final_grand_total:,.2f}</div>
                    </div>
                </div>
                """, unsafe_allow_html=True)

            tc_col, sig_col = st.columns([7.5, 2.5])
            with tc_col:
                default_terms = (
                    "(1) All payments should be made as per agreed terms.\n"
                    "(2) Subject to Tinsukia / Guwahati (Assam) Jurisdiction."
                )
                st.text_area("Terms & Conditions", value=default_terms, height=110)
            with sig_col:
                st.file_uploader("✍️ Add Signature", type=["png", "jpg", "jpeg"], key="inv_sig")

            st.markdown("<hr style='margin:18px 0;'>", unsafe_allow_html=True)
            act_c1, act_c2, act_c3 = st.columns([2.2, 5.3, 2.5])
            with act_c1:
                if st.button("Save As Draft", use_container_width=True):
                    st.session_state.draft_invoices.append({"Invoice_No": inv_no_val, "Date": str(inv_date_val), "Client": selected_billed_to, "Total": final_grand_total})
                    st.success("Saved to Drafts!")
            with act_c3:
                if st.button("Save and Continue", type="primary", use_container_width=True):
                    if "Inter-State" in tax_type_choice:
                        cgst_v, sgst_v, igst_v = 0.0, 0.0, round(total_gst_amt, 2)
                    else:
                        cgst_v = round(total_gst_amt / 2.0, 2)
                        sgst_v = round(total_gst_amt - cgst_v, 2)
                        igst_v = 0.0
                    new_sale_row = pd.DataFrame([{
                        "Date": str(inv_date_val),
                        "Invoice_No": inv_no_val,
                        "Platform": selected_billed_to,
                        "Product_Name": first_item_title,
                        "SKU": first_item_hsn,
                        "Qty": total_qty_sum,
                        "Selling_Price": final_grand_total,
                        "GST_Rate": first_gst_rate,
                        "Taxable_Value": round(sub_total_taxable, 2),
                        "CGST": cgst_v,
                        "SGST": sgst_v,
                        "IGST": igst_v,
                        "Total": round(final_grand_total, 2),
                        "Credit_Note_Ref": f"BIZ:{selected_billed_by.split('•')[0].strip()}"
                    }])
                    updated_s = pd.concat([sales_df, new_sale_row], ignore_index=True)
                    conn.update(worksheet="Sales", data=updated_s)
                    st.session_state.sales_df = updated_s
                    sync_monthly_gst_summary_to_sheet(updated_s)
                    st.success(f"Invoice {inv_no_val} Saved to Google Sheets!")
                    st.session_state.page = "Invoices"
                    st.rerun()

        with tab_ui:
            st.markdown("### ⬆️ Upload Bulk Sales / Marketplace Invoices")
            bulk_f = st.file_uploader("Choose Excel or CSV Invoice File", type=["xlsx", "csv"])
            if bulk_f:
                bdf = parse_uploaded(bulk_f)
                st.dataframe(bdf.head(20), use_container_width=True)
        st.markdown('</div>', unsafe_allow_html=True)

# ==============================================================================
# PAGE 3: FILINGS -> GSTR-1 FILING
# ==============================================================================
elif current_page == "GSTR-1 Filing":
    st.markdown("### 📄 GSTR-1 Filing")
    st.caption("Combine sales from Meesho, your GK FinDesk invoices, and manual uploads into a single GSTR-1 return. Select one or more platforms below.")

    f1, f2, f3, f4 = st.columns([3, 3, 3, 1])
    filing_type = f1.selectbox("Type of Filing *", ["Monthly", "Quarterly"], key="g1_type")
    months_list = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    sel_month = f2.selectbox("Month *", months_list, index=11, key="g1_month")
    sel_year = f3.selectbox("Year *", ["2026", "2025", "2027"], index=0, key="g1_year")
    with f4:
        st.markdown("<div style='height:28px;'></div>", unsafe_allow_html=True)
        if st.button("Reset", key="g1_reset", use_container_width=True):
            st.rerun()

    fp_code = f"{str(months_list.index(sel_month) + 1).zfill(2)}{sel_year}"

    st.markdown("#### Platforms")
    c_m, c_f, c_a, c_b, c_man = st.columns(5)

    with c_m:
        st.markdown("""
        <div class="b-plat-card-active">
            <div style="display:flex; justify-content:space-between;"><span class="pill-b2c">B2C • MONTHLY</span><span style="color:#10b981; font-weight:800;">✔</span></div>
            <div style="font-weight:700; font-size:15.5px; margin-top:4px;">🛍️ Meesho</div>
            <div style="font-size:11.5px; color:#64748b; margin-top:4px;">From Meesho Supplier Panel → Payments → Tax Invoices &amp; Reports.</div>
        </div>
        """, unsafe_allow_html=True)
        with st.popover("✏️ Edit Data", use_container_width=True):
            m_sales_file = st.file_uploader("TCS Sales Report (tcs_sales.xlsx/csv)", type=["xlsx", "csv"], key="g1_ms")
            m_ret_file = st.file_uploader("TCS Sales Return (tcs_sales_return.xlsx)", type=["xlsx", "csv"], key="g1_mr")

    with c_f:
        st.markdown("""
        <div class="b-plat-card">
            <span class="pill-b2c">B2C • MONTHLY</span>
            <div style="font-weight:700; font-size:15.5px; margin-top:4px;">🛒 Flipkart</div>
            <div style="font-size:11.5px; color:#64748b; margin-top:4px;">From Flipkart Seller Hub → Reports → Sales Report.</div>
        </div>
        """, unsafe_allow_html=True)
        with st.popover("⬆️ Upload Data", use_container_width=True):
            f_sales_file = st.file_uploader("Upload Flipkart B2C Sales Report", type=["xlsx", "csv"], key="g1_fs")

    with c_a:
        st.markdown("""
        <div class="b-plat-card">
            <span class="pill-b2c">B2C • MONTHLY</span>
            <div style="font-weight:700; font-size:15.5px; margin-top:4px;">📦 Amazon</div>
            <div style="font-size:11.5px; color:#64748b; margin-top:4px;">From Amazon Seller Central → Reports → Tax Document Library → MTR.</div>
        </div>
        """, unsafe_allow_html=True)
        with st.popover("⬆️ Upload Data", use_container_width=True):
            a_sales_file = st.file_uploader("Upload Amazon MTR B2C Report", type=["xlsx", "csv"], key="g1_as")

    with c_b:
        st.markdown("""
        <div class="b-plat-card">
            <span class="pill-b2c">Invoices • MONTHLY</span>
            <div style="font-weight:700; font-size:15.5px; margin-top:4px;">🏢 GK FinDesk</div>
            <div style="font-size:11.5px; color:#64748b; margin-top:4px;">Include sales invoices you've raised in GK FinDesk during this period.</div>
        </div>
        """, unsafe_allow_html=True)
        with st.popover("📅 Select Date", use_container_width=True):
            inc_findesk = st.checkbox("Include GK FinDesk Google Sheet Invoices", value=True, key="g1_inc_b")
            st.caption(f"Total Saved Invoices in DB: {len(sales_df)}")

    with c_man:
        st.markdown("""
        <div class="b-plat-card">
            <span class="pill-b2c">Upload • MONTHLY</span>
            <div style="font-weight:700; font-size:15.5px; margin-top:4px;">📄 Manual</div>
            <div style="font-size:11.5px; color:#64748b; margin-top:4px;">Upload an Excel of sales that live outside GK FinDesk or e-commerce.</div>
        </div>
        """, unsafe_allow_html=True)
        with st.popover("⬆️ Upload Data", use_container_width=True):
            man_file = st.file_uploader("Upload Manual B2C Excel / CSV", type=["xlsx", "csv"], key="g1_man")

    ab1, ab2 = st.columns([8.2, 1.8])
    with ab2:
        analyze_clicked = st.button("Analyze", type="primary", use_container_width=True)

    target_ym_g1 = f"{sel_year}-{str(months_list.index(sel_month) + 1).zfill(2)}"
    dfs = []
    if m_sales_file: dfs.append(standardize_b2c_df(parse_uploaded(m_sales_file), "Meesho", 1))
    if m_ret_file: dfs.append(standardize_b2c_df(parse_uploaded(m_ret_file), "Meesho Return", -1))
    if f_sales_file: dfs.append(standardize_b2c_df(parse_uploaded(f_sales_file), "Flipkart", 1))
    if a_sales_file: dfs.append(standardize_b2c_df(parse_uploaded(a_sales_file), "Amazon", 1))
    if man_file: dfs.append(standardize_b2c_df(parse_uploaded(man_file), "Manual", 1))

    # Separate GK FinDesk invoices for selected Month/Year into B2B (PDL) and B2C
    b2b_rows = []
    b2b_grouped_json = {}
    if inc_findesk and not sales_df.empty:
        s_g1 = sales_df.copy()
        s_g1["_dt"] = pd.to_datetime(s_g1["Date"], errors="coerce")
        s_g1 = s_g1[s_g1["_dt"].dt.strftime("%Y-%m") == target_ym_g1]

        is_pdl_mask = s_g1["Platform"].astype(str).str.contains("PDL|Phonographic", case=False, na=False)
        pdl_g1 = s_g1[is_pdl_mask]
        b2c_findesk = s_g1[~is_pdl_mask]

        # Build B2B JSON & summary for PDL invoices
        for _, r in pdl_g1.iterrows():
            ctin = "27AAJCP0626K1Z9"
            pos = "27"
            inum = str(r.get("Invoice_No", "")).strip()
            idt = r["_dt"].strftime("%d-%m-%Y")
            txval = round(float(pd.to_numeric(r.get("Taxable_Value", 0.0), errors="coerce") or 0.0), 2)
            rt = int(round(float(pd.to_numeric(r.get("GST_Rate", 18.0), errors="coerce") or 18.0)))
            iamt = round(float(pd.to_numeric(r.get("IGST", 0.0), errors="coerce") or 0.0), 2)
            val = round(float(pd.to_numeric(r.get("Total", txval + iamt), errors="coerce") or (txval + iamt)), 2)

            inv_obj = {
                "inum": inum,
                "idt": idt,
                "val": val,
                "pos": pos,
                "rchrg": "N",
                "inv_typ": "R",
                "itms": [
                    {
                        "num": int(f"{rt}01"),
                        "itm_det": {
                            "txval": txval,
                            "rt": rt,
                            "iamt": iamt,
                            "csamt": 0
                        }
                    }
                ]
            }
            b2b_grouped_json.setdefault(ctin, []).append(inv_obj)
            b2b_rows.append({
                "Invoice No": inum,
                "Invoice Date": idt,
                "Buyer": "Phonographic Digital Ltd. (PDL)",
                "Buyer GSTIN": ctin,
                "POS": pos,
                "GST Rate (%)": rt,
                "Taxable Value (₹)": txval,
                "IGST (₹)": iamt,
                "Invoice Value (₹)": val
            })

        # Add non-PDL GK FinDesk invoices to B2C
        if not b2c_findesk.empty:
            db_temp = pd.DataFrame()
            db_temp["Source"] = "GK FinDesk"
            db_temp["POS"] = b2c_findesk.apply(
                lambda r: "27" if pd.to_numeric(r.get("IGST", 0), errors="coerce") > 0 else home_state_code,
                axis=1
            )
            db_temp["GST_Rate"] = pd.to_numeric(b2c_findesk["GST_Rate"], errors="coerce").fillna(3.0)
            db_temp["Taxable_Value"] = pd.to_numeric(b2c_findesk["Taxable_Value"], errors="coerce").fillna(0.0)
            dfs.append(db_temp)

    b2b_entries = [{"ctin": ctin, "inv": invs} for ctin, invs in b2b_grouped_json.items()]

    if (dfs or b2b_entries) and (analyze_clicked or m_sales_file or f_sales_file or a_sales_file or man_file or b2b_entries):
        b2cs_entries, summary_rows = [], []
        if dfs:
            combined = pd.concat(dfs, ignore_index=True)
            grouped = combined.groupby(["POS", "GST_Rate"], as_index=False)["Taxable_Value"].sum()
            grouped["Taxable_Value"] = grouped["Taxable_Value"].round(2)

            for _, row in grouped.iterrows():
                pos, rt, txval = str(row["POS"]).zfill(2), float(row["GST_Rate"]), round(float(row["Taxable_Value"]), 2)
                if txval == 0: continue
                is_intra = (pos == home_state_code)
                if is_intra:
                    camt, samt, iamt = round(txval * (rt / 200.0), 2), round(txval * (rt / 200.0), 2), 0.0
                    b2cs_entries.append({"sply_ty": "INTRA", "pos": pos, "typ": "OE", "txval": txval, "rt": rt, "camt": camt, "samt": samt, "csamt": 0.0})
                else:
                    iamt, camt, samt = round(txval * (rt / 100.0), 2), 0.0, 0.0
                    b2cs_entries.append({"sply_ty": "INTER", "pos": pos, "typ": "OE", "txval": txval, "rt": rt, "iamt": iamt, "csamt": 0.0})
                summary_rows.append({"POS": pos, "Supply": "INTRA" if is_intra else "INTER", "GST Rate (%)": rt, "Taxable Value (₹)": txval, "IGST (₹)": iamt, "CGST (₹)": camt, "SGST (₹)": samt})

        b2b_df = pd.DataFrame(b2b_rows)
        sum_df = pd.DataFrame(summary_rows)

        st.markdown(f"#### GSTR-1 Analyzed Summary ({sel_month} {sel_year})")
        if not b2b_df.empty:
            st.markdown("##### 🏢 Table 4A — B2B Invoices (PDL / Registered Buyers)")
            st.dataframe(b2b_df, use_container_width=True, hide_index=True)
        if not sum_df.empty:
            st.markdown("##### 🛍️ Table 7 — B2C (Others) Summary (Meesho / Amazon / Flipkart)")
            st.dataframe(sum_df, use_container_width=True, hide_index=True)

        gstr1_payload = {
            "gstin": st.session_state.user_gstin,
            "fp": fp_code,
            "version": "GST3.1.6",
            "hash": "hash"
        }
        if b2b_entries:
            gstr1_payload["b2b"] = b2b_entries
        if b2cs_entries:
            gstr1_payload["b2cs"] = b2cs_entries

        gstr1_json_str = json.dumps(gstr1_payload, indent=2)
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            if not b2b_df.empty:
                b2b_df.to_excel(writer, index=False, sheet_name="GSTR1_B2B")
            if not sum_df.empty:
                sum_df.to_excel(writer, index=False, sheet_name="GSTR1_B2CS")
            if b2b_df.empty and sum_df.empty:
                pd.DataFrame().to_excel(writer, index=False, sheet_name="Empty")

        if analyze_clicked:
            st.session_state.saved_reports.append({"Type": "GSTR-1", "Period": f"{sel_month} {sel_year}", "Generated_On": str(date.today()), "JSON": gstr1_json_str})
    else:
        st.markdown('<div class="empty-state-box">Choose your sources and click Analyze to begin.</div>', unsafe_allow_html=True)
        gstr1_json_str = json.dumps({"gstin": st.session_state.user_gstin, "fp": fp_code, "b2b": [], "b2cs": []}, indent=2)
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            pd.DataFrame().to_excel(writer, index=False)

    st.markdown("<br>", unsafe_allow_html=True)
    bot1, bot2, bot3, bot4 = st.columns([3.8, 1.8, 1.9, 2.5])
    with bot2:
        with st.popover("📋 Copy Totals", use_container_width=True):
            st.code(gstr1_json_str[:300])
    with bot3:
        st.download_button("⬇️ Download Excel", excel_buf.getvalue(), file_name=f"GSTR1_{fp_code}.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)
    with bot4:
        st.download_button("⬇️ Download JSON (for GST portal)", gstr1_json_str, file_name=f"GSTR1_{st.session_state.user_gstin}_{fp_code}.json", mime="application/json", type="primary", use_container_width=True)

# ==============================================================================
# PAGE 4: FILINGS -> GSTR-3B FILING
# ==============================================================================
elif current_page == "GSTR-3B Filing":
    st.markdown("### 📑 GSTR-3B Filing")
    st.caption("Outward supplies (Table 3.1/3.2) are re-computed from the same Meesho/GK FinDesk/manual sources as GSTR-1. Eligible/ineligible ITC (Table 4) comes from the GSTR-2B JSON you download from the GST portal.")

    f1, f2, f3, f4 = st.columns([3, 3, 3, 1])
    filing_type_3b = f1.selectbox("Type of Filing *", ["Monthly", "Quarterly"], key="g3_type")
    months_list = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    sel_month_3b = f2.selectbox("Month *", months_list, index=11, key="g3_month")
    sel_year_3b = f3.selectbox("Year *", ["2026", "2025", "2027"], index=0, key="g3_year")
    with f4:
        st.markdown("<div style='height:28px;'></div>", unsafe_allow_html=True)
        st.button("Reset", key="g3_reset", use_container_width=True)

    fp_3b = f"{str(months_list.index(sel_month_3b) + 1).zfill(2)}{sel_year_3b}"

    st.markdown("""
    <div class="gstr2b-green-box">
        <div style="font-weight:700; color:#14532d; font-size:14px; margin-bottom:4px;">GSTR-2B (ITC source) <span style="color:#dc2626;">*</span></div>
        <div style="font-size:12px; color:#166534;">Download from GST Portal → Services → Returns → GSTR-2B → Download JSON.</div>
    </div>
    """, unsafe_allow_html=True)
    g2b_file = st.file_uploader("⬆️ Choose GSTR-2B .json file", type=["json"], key="g3_2b")

    st.markdown("#### Outward Supply Sources")
    chk_meesho_3b = st.checkbox("Meesho e-commerce sales (From Meesho Supplier Panel → Payments → Tax Invoices & Reports)", value=True)
    if chk_meesho_3b:
        u1, u2, u3 = st.columns(3)
        tcs_s_3b = u1.file_uploader("TCS Sales Report * (tcs_sales.xlsx)", type=["xlsx", "csv"], key="3b_u1")
        tcs_r_3b = u2.file_uploader("TCS Sales Return Report * (tcs_sales_return.xlsx)", type=["xlsx", "csv"], key="3b_u2")
        tax_i_3b = u3.file_uploader("Tax Invoice Details * (Tax_invoice_details.xlsx)", type=["xlsx", "csv"], key="3b_u3")
    else:
        tcs_s_3b, tcs_r_3b, tax_i_3b = None, None, None

    chk_findesk_3b = st.checkbox("GK FinDesk invoices (my own sales & PDL invoices)", value=True)
    chk_manual_3b = st.checkbox("Manual sales upload — Same template as GSTR-1's manual upload.")
    man_3b_file = st.file_uploader("Upload Manual Sales Excel", type=["xlsx", "csv"], key="3b_man") if chk_manual_3b else None

    gen_3b = st.button("📄 Generate GSTR-3B", type="primary")

    if gen_3b or tcs_s_3b or chk_findesk_3b:
        out_dfs = []
        if tcs_s_3b: out_dfs.append(standardize_b2c_df(parse_uploaded(tcs_s_3b), "Meesho", 1))
        if tcs_r_3b: out_dfs.append(standardize_b2c_df(parse_uploaded(tcs_r_3b), "Meesho Return", -1))
        if man_3b_file: out_dfs.append(standardize_b2c_df(parse_uploaded(man_3b_file), "Manual", 1))
        if chk_findesk_3b and not sales_df.empty:
            pos_series = sales_df.apply(
                lambda r: "27" if ("PDL" in str(r.get("Platform", "")) or "Phonographic" in str(r.get("Platform", "")) or pd.to_numeric(r.get("IGST", 0), errors="coerce") > 0) else home_state_code,
                axis=1
            )
            db_s = pd.DataFrame({
                "Source": "GK FinDesk",
                "POS": pos_series,
                "GST_Rate": pd.to_numeric(sales_df["GST_Rate"], errors="coerce").fillna(3.0),
                "Taxable_Value": pd.to_numeric(sales_df["Taxable_Value"], errors="coerce").fillna(0.0)
            })
            out_dfs.append(db_s)

        tx_tot, igst_tot, cgst_tot, sgst_tot = 0.0, 0.0, 0.0, 0.0
        if out_dfs:
            c3b = pd.concat(out_dfs, ignore_index=True)
            for _, r in c3b.iterrows():
                tx = float(r["Taxable_Value"])
                rt = float(r["GST_Rate"])
                tx_tot += tx
                if str(r["POS"]).zfill(2) == home_state_code:
                    cgst_tot += tx * (rt / 200.0)
                    sgst_tot += tx * (rt / 200.0)
                else:
                    igst_tot += tx * (rt / 100.0)

        itc_claim = pd.to_numeric(purch_df["ITC_Claimed"], errors="coerce").sum() if not purch_df.empty else 0.0
        st.markdown("#### Computed GSTR-3B Summary (Table 3.1 & Table 4 Eligible ITC)")
        st.dataframe(pd.DataFrame([{"Outward Taxable (₹)": round(tx_tot, 2), "Output IGST (₹)": round(igst_tot, 2), "Output CGST (₹)": round(cgst_tot, 2), "Output SGST (₹)": round(sgst_tot, 2), "Eligible ITC from Bills/RCM (₹)": round(itc_claim, 2)}]), use_container_width=True)
        g3b_json = json.dumps({"gstin": st.session_state.user_gstin, "ret_period": fp_3b, "sup_details": {"osup_det": {"txval": round(tx_tot, 2), "iamt": round(igst_tot, 2), "camt": round(cgst_tot, 2), "samt": round(sgst_tot, 2)}}, "itc_elg": {"itc_avl": [{"ty": "OTH", "iamt": 0.0, "camt": round(itc_claim/2, 2), "samt": round(itc_claim/2, 2)}]}}, indent=2)
        st.download_button("⬇️ Download GSTR-3B JSON (for GST Portal)", g3b_json, file_name=f"GSTR3B_{fp_3b}.json", mime="application/json", type="primary")

# ==============================================================================
# PAGE 5: SALES -> INVOICES
# ==============================================================================
elif current_page == "Invoices":
    ih1, ih2 = st.columns([4.5, 5.5])
    with ih1:
        st.markdown("## Invoice Dashboard")
        st.caption("Manage and track all your invoices in one place")
    with ih2:
        b1, b2, b3, b4 = st.columns(4)
        with b1:
            st.download_button("📥 Export Data", sales_df.to_csv(index=False), "sales_invoices.csv", "text/csv", use_container_width=True)
        with b2:
            if st.button("🎵 PDL Invoice", use_container_width=True):
                st.session_state.page = "PDL Tax Invoice"
                st.rerun()
        with b3:
            if st.button("⬆️ Upload Invoice", use_container_width=True):
                st.session_state.page = "Upload Invoice"
                st.rerun()
        with b4:
            if st.button("➕ Issue Invoice", type="primary", use_container_width=True):
                st.session_state.page = "Create Invoice"
                st.rerun()

    sub_tabs = st.tabs(["All Invoices", "Generator", "Upload Invoice", "Drafts", "Expenses", "Bills Manager"])
    with sub_tabs[0]:
        total_inv_count = len(sales_df)
        total_inv_amt = pd.to_numeric(sales_df["Total"], errors="coerce").sum() if not sales_df.empty else 0.0

        mc1, mc2, mc3, mc4 = st.columns(4)
        with mc1: st.markdown(f'<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Total Invoices 📄</div><div style="font-size:26px; font-weight:800; margin:6px 0;">{total_inv_count}</div><div style="font-size:12px; color:#94a3b8;">All time invoices</div></div>', unsafe_allow_html=True)
        with mc2: st.markdown(f'<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Total Amount ₹</div><div style="font-size:26px; font-weight:800; margin:6px 0;">₹{total_inv_amt:,.0f}</div><div style="font-size:12px; color:#10b981;">+₹{total_inv_amt:,.0f} in last 30 days</div></div>', unsafe_allow_html=True)
        with mc3: st.markdown('<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Pending Invoices 🕒</div><div style="font-size:26px; font-weight:800; margin:6px 0;">0</div><div style="font-size:12px; color:#94a3b8;">Amount: ₹0</div></div>', unsafe_allow_html=True)
        with mc4: st.markdown('<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Overdue ❗</div><div style="font-size:26px; font-weight:800; margin:6px 0;">0</div><div style="font-size:12px; color:#ef4444;">Amount: ₹0</div></div>', unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)
        fl1, fl2, fl3, fl4, fl5 = st.columns([4, 1.5, 1.5, 1.5, 1.5])
        q_inv = fl1.text_input("🔍 Search by clients, invoice number", label_visibility="collapsed", placeholder="🔍 Search by clients, invoice number")
        fl2.selectbox("Status", ["Status: All", "Paid", "Pending"], label_visibility="collapsed")
        fl3.selectbox("Dates", ["All dates", "This Month", "Last 30 days"], label_visibility="collapsed")
        fl4.selectbox("Clients", ["All Clients", "PDL", "Meesho", "Amazon", "Flipkart"], label_visibility="collapsed")
        fl5.selectbox("Amount", ["Amount: All", "High to Low"], label_visibility="collapsed")

        if sales_df.empty:
            st.markdown('<div class="empty-state-box">📄<br><b>No results found</b></div>', unsafe_allow_html=True)
        else:
            disp_s = sales_df[sales_df["Invoice_No"].astype(str).str.contains(q_inv, case=False, na=False) | sales_df["Platform"].astype(str).str.contains(q_inv, case=False, na=False)] if q_inv else sales_df
            st.dataframe(disp_s, use_container_width=True)

    with sub_tabs[3]:
        if st.session_state.draft_invoices:
            st.dataframe(pd.DataFrame(st.session_state.draft_invoices), use_container_width=True)
        else:
            st.info("No draft invoices saved yet.")

# ==============================================================================
# PAGE 6: PURCHASES -> BILLS & OTHER EXPENSES
# ==============================================================================
elif current_page in ["Bills", "Other Expenses"]:
    bh1, bh2 = st.columns([4.5, 5.5])
    with bh1:
        st.caption("Bills Manager")
        st.markdown("## Bills & Expenses")
        st.caption("Track and manage your business expenses and vendor bills")
    with bh2:
        b1, b2, b3, b4 = st.columns(4)
        with b1:
            st.download_button("📥 Export Report", purch_df.to_csv(index=False), "purchase_bills.csv", "text/csv", use_container_width=True)
        with b2:
            if st.button("🏠 Rent RCM", use_container_width=True):
                st.session_state.page = "Rent Self-Invoice"
                st.rerun()
        with b3:
            if st.button("📙 Export GSTR-3B", key="b_3b", use_container_width=True):
                st.session_state.page = "GSTR-3B Filing"
                st.rerun()
        with b4:
            with st.popover("➕ Add Bill", use_container_width=True):
                with st.form("add_bill_modal"):
                    st.markdown("**Add Vendor Purchase Bill (ITC)**")
                    p_date = st.date_input("Bill Date", date.today())
                    p_bill = st.text_input("Bill / Invoice ID", f"BILL-{len(purch_df)+101}")
                    p_supp = st.text_input("Vendor / Supplier Name", "Guwahati Wholesale Jewellery")
                    p_cat = st.selectbox("Category", ["Studio / Music Equipment", "Imitation Jewellery Stock", "Packaging Material", "Courier / Shipping", "Other Expense"])
                    p_tot = st.number_input("Total Bill Amount Paid (₹)", min_value=1.0, value=1500.0)
                    p_gst = st.selectbox("GST % on Bill", [3, 5, 12, 18], index=3)
                    if st.form_submit_button("✅ Save Vendor Bill", type="primary"):
                        tx = round(p_tot / (1 + (p_gst / 100)), 2)
                        itc = round(p_tot - tx, 2)
                        new_p = pd.DataFrame([{"Date": str(p_date), "Bill_No": p_bill, "Supplier_Name": p_supp, "Category": p_cat, "Total_Bill_Amount": p_tot, "GST_Rate": p_gst, "Taxable_Amount": tx, "ITC_Claimed": itc}])
                        updated_p = pd.concat([purch_df, new_p], ignore_index=True)
                        conn.update(worksheet="Purchases", data=updated_p)
                        st.session_state.purch_df = updated_p
                        st.success("Vendor Bill Saved!")
                        st.rerun()

    b_tabs = st.tabs(["Bills Manager", "Expenses", "All Invoices", "Generator", "Upload Invoice", "Drafts"])
    with b_tabs[0]:
        tot_bills = len(purch_df)
        tot_paid = pd.to_numeric(purch_df["Total_Bill_Amount"], errors="coerce").sum() if not purch_df.empty else 0.0

        mc1, mc2, mc3, mc4 = st.columns(4)
        with mc1: st.markdown('<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Bills to Pay ❗</div><div style="font-size:26px; font-weight:800; margin:6px 0;">0</div><div style="font-size:12px; color:#94a3b8;">Pending vendor bills</div></div>', unsafe_allow_html=True)
        with mc2: st.markdown('<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Total Payable ₹</div><div style="font-size:26px; font-weight:800; margin:6px 0;">₹0</div><div style="font-size:12px; color:#94a3b8;">Due in next 30 days</div></div>', unsafe_allow_html=True)
        with mc3: st.markdown(f'<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Paid (Last 30d) ✔</div><div style="font-size:26px; font-weight:800; margin:6px 0;">₹{tot_paid:,.0f}</div><div style="font-size:12px; color:#10b981;">{tot_bills} bills recorded</div></div>', unsafe_allow_html=True)
        with mc4: st.markdown('<div class="b-metric-card"><div style="color:#64748b; font-size:13px;">Overdue ↻</div><div style="font-size:26px; font-weight:800; margin:6px 0;">₹0</div><div style="font-size:12px; color:#94a3b8;">Past due date</div></div>', unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)
        s1, s2, s3, s4 = st.columns([5, 1.6, 1.6, 1.8])
        q_bill = s1.text_input("🔍 Search bills...", label_visibility="collapsed", placeholder="🔍 Search bills...")
        s2.selectbox("St", ["Status: All", "Paid", "Unpaid"], label_visibility="collapsed")
        s3.selectbox("Vn", ["Vendor", "All Vendors"], label_visibility="collapsed")
        s4.selectbox("Dt", ["Bill date: All dates", "This Month"], label_visibility="collapsed")

        if purch_df.empty:
            st.markdown('<div class="empty-state-box">🧾<br><b>No results found</b></div>', unsafe_allow_html=True)
        else:
            disp_p = purch_df[purch_df["Supplier_Name"].astype(str).str.contains(q_bill, case=False, na=False) | purch_df["Bill_No"].astype(str).str.contains(q_bill, case=False, na=False)] if q_bill else purch_df
            st.dataframe(disp_p, use_container_width=True)

# ==============================================================================
# PAGE 7: KHATA BOOK
# ==============================================================================
elif current_page == "Khata Book":
    kh1, kh2 = st.columns([8, 2])
    with kh1:
        st.markdown("### 📖 Khata Book")
        st.caption("Track credit and payments with customers")
    with kh2:
        if st.button("🔄 Refresh", use_container_width=True):
            st.rerun()

    t_c1, t_c2, _ = st.columns([1.5, 1.5, 7])
    if t_c1.button("👥 Customers", type="primary" if st.session_state.khata_mode == "Customers" else "secondary", use_container_width=True):
        st.session_state.khata_mode = "Customers"
        st.rerun()
    if t_c2.button("🏪 Vendors", type="primary" if st.session_state.khata_mode == "Vendors" else "secondary", use_container_width=True):
        st.session_state.khata_mode = "Vendors"
        st.rerun()

    party_df = pd.DataFrame(st.session_state.parties_list)
    sub_p = party_df[party_df["Type"] == ("Customer" if st.session_state.khata_mode == "Customers" else "Vendor")] if not party_df.empty else pd.DataFrame()
    tot_out = sub_p["Balance"].sum() if not sub_p.empty else 0.0
    cust_cnt = len(sub_p[sub_p["Balance"] > 0]) if not sub_p.empty else 0

    km1, km2, km3, km4 = st.columns(4)
    with km1: st.markdown(f'<div class="b-metric-card"><div style="display:flex; justify-content:space-between;"><span style="color:#10b981; font-weight:700;">📈</span><span style="background:#dcfce7; color:#15803d; font-size:10px; font-weight:700; padding:2px 8px; border-radius:10px;">To Receive</span></div><div style="font-size:26px; font-weight:800; margin-top:10px;">₹{tot_out:,.0f}</div><div style="font-size:12px; color:#64748b;">Outstanding from {st.session_state.khata_mode.lower()}</div></div>', unsafe_allow_html=True)
    with km2: st.markdown('<div class="b-metric-card"><div style="display:flex; justify-content:space-between;"><span>❗</span><span style="background:#fee2e2; color:#b91c1c; font-size:10px; font-weight:700; padding:2px 8px; border-radius:10px;">0 overdue</span></div><div style="font-size:26px; font-weight:800; margin-top:10px;">₹0</div><div style="font-size:12px; color:#64748b;">Past due date</div></div>', unsafe_allow_html=True)
    with km3: st.markdown(f'<div class="b-metric-card"><span style="color:#4f46e5; font-weight:700;">₹</span><div style="font-size:26px; font-weight:800; margin-top:10px;">₹{tot_out:,.0f}</div><div style="font-size:12px; color:#64748b;">Net Balance</div></div>', unsafe_allow_html=True)
    with km4: st.markdown(f'<div class="b-metric-card"><span style="color:#6366f1;">👥</span><div style="font-size:26px; font-weight:800; margin-top:10px;">{cust_cnt}</div><div style="font-size:12px; color:#64748b;">{st.session_state.khata_mode} with balance</div></div>', unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)
    kl, kr = st.columns([6.5, 3.5])
    with kl:
        sc1, sc2 = st.columns([5, 5])
        sc1.markdown(f"#### {st.session_state.khata_mode}")
        q_k = sc2.text_input("Search", placeholder=f"🔍 Search {st.session_state.khata_mode.lower()}...", label_visibility="collapsed")

        st.markdown("""
        <div class="b-section-box">
            <div style="font-size:16px; font-weight:700; color:#0f172a;">Khata Book — Credit tracking simplified.</div>
            <div style="font-size:12.5px; color:#64748b; margin:6px 0 14px 0;">Track credit given to customers and payments received, all in one place.</div>
            <div style="font-size:12.5px; color:#475569; margin-bottom:4px;">✔ Track credit given and payments received</div>
            <div style="font-size:12.5px; color:#475569; margin-bottom:4px;">✔ Send payment reminders to customers</div>
            <div style="font-size:12.5px; color:#475569; margin-bottom:14px;">✔ Convert credits to invoices automatically</div>
        </div>
        """, unsafe_allow_html=True)

        with st.popover(f"➕ Add your first {st.session_state.khata_mode[:-1]}"):
            with st.form("khata_add_form"):
                k_name = st.text_input("Name *")
                k_phone = st.text_input("Mobile Number")
                k_bal = st.number_input("Opening Credit Balance (₹)", value=0.0, step=100.0)
                if st.form_submit_button("Save Entry", type="primary"):
                    st.session_state.parties_list.append({"Name": k_name, "Type": st.session_state.khata_mode[:-1], "Phone": k_phone, "GSTIN": "Unregistered", "Balance": k_bal, "Due_Date": str(date.today())})
                    st.rerun()

        if not sub_p.empty:
            st.dataframe(sub_p, use_container_width=True)

    with kr:
        st.markdown('<div class="b-section-box"><div style="font-weight:700;">📉 Top Outstanding</div><div style="font-size:12.5px; color:#94a3b8; text-align:center; padding:25px 0;">No outstanding balances</div></div>', unsafe_allow_html=True)
        st.markdown('<div class="b-section-box"><div style="font-weight:700;">🕒 Recent Transactions</div><div style="font-size:12.5px; color:#94a3b8; text-align:center; padding:25px 0;">No recent transactions</div></div>', unsafe_allow_html=True)

# ==============================================================================
# PAGE 8: PRICING & OTHER MODULES
# ==============================================================================
elif current_page == "Pricing":
    st.markdown("## 👑 Pricing & Profit Margin Calculator")
    p_tab1, p_tab2, p_tab3 = st.tabs(["🛒 Amazon India Fee & Profit Calculator", "🟡 Flipkart Fee & Profit Calculator", "🛍️ Meesho / Standard Calculator"])

    with p_tab1:
        st.caption("Exact Amazon India Referral Fees, Easy Ship / Self Ship Closing Fees, Return/RTO Buffer, 18% GST on Fees, and Real Net Profit.")
        AMAZON_REFERRAL_FEES = {
            "Fashion Jewellery": (0.0, 0.0, 0.0, 22.5),
            "Watches": (0.0, 0.0, 0.0, 15.0),
            "Headphones & Earphones": (0.0, 0.0, 0.0, 18.0),
            "Books": (2.0, 2.0, 4.0, 13.5),
            "Clothing & Apparel": (5.0, 5.0, 14.0, 17.0),
            "Footwear": (5.0, 5.0, 11.0, 14.0),
            "Beauty & Cosmetics": (4.0, 7.5, 13.0, 17.0),
            "Home & Kitchen": (4.5, 9.0, 10.0, 15.0),
            "Electronics": (4.5, 6.0, 7.0, 9.0),
            "Mobile Phones & Tablets": (4.0, 4.0, 4.5, 5.0),
            "Computers & Laptops": (4.0, 5.0, 5.5, 6.0),
            "Personal Care Appliances": (4.5, 6.5, 8.0, 10.0),
            "Grocery & Gourmet": (3.5, 4.5, 5.0, 5.5),
            "Furniture": (6.0, 9.0, 11.5, 14.5),
            "Toys & Games": (4.5, 6.0, 7.5, 9.5),
            "Sports & Fitness": (4.5, 6.0, 7.5, 9.0),
            "Baby Products": (4.0, 5.0, 5.5, 6.0),
            "Automotive": (6.0, 8.5, 9.5, 11.0),
            "Pet Supplies": (4.0, 5.5, 5.5, 6.5),
            "Health & Nutrition": (5.0, 6.5, 7.5, 9.0),
            "Large Appliances": (4.0, 4.5, 5.0, 5.5),
            "Small Appliances": (4.0, 4.5, 5.0, 5.5),
            "Other": (6.0, 9.0, 12.0, 15.0),
        }

        ac1, ac2 = st.columns([5, 5])
        with ac1:
            amz_sku = st.text_input("SKU Code", "GK-AMZ-001", key="amz_sku")
            amz_name = st.text_input("Product Name", "GK Collection Fashion Jewellery", key="amz_name")
            amz_cat = st.selectbox("Amazon Category", list(AMAZON_REFERRAL_FEES.keys()), index=0, key="amz_cat")
            amz_ship_mode = st.radio("Fulfillment Mode", ["Easy Ship", "Self Ship"], horizontal=True, key="amz_mode")

            a_r1, a_r2 = st.columns(2)
            amz_sp = a_r1.number_input("Amazon Selling Price (₹)", min_value=1.0, value=299.0, step=10.0, key="amz_sp")
            amz_gst_slab = a_r2.selectbox("Product GST %", [0, 3, 5, 12, 18, 28], index=1, key="amz_gst")

            a_r3, a_r4, a_r5, a_r6 = st.columns(4)
            amz_buy = a_r3.number_input("Buy Cost (₹)", min_value=0.0, value=80.0, step=10.0, key="amz_buy")
            amz_pack = a_r4.number_input("Packaging (₹)", min_value=0.0, value=15.0, step=5.0, key="amz_pack")
            amz_ship_cost = a_r5.number_input("Shipping (₹)", min_value=0.0, value=65.0, step=5.0, key="amz_ship")
            amz_rto_buf = a_r6.number_input("Return/RTO Buffer (₹)", min_value=0.0, value=30.0, step=5.0, key="amz_rto")

        if amz_sp <= 300:
            band_idx = 0
        elif amz_sp <= 500:
            band_idx = 1
        elif amz_sp <= 1000:
            band_idx = 2
        else:
            band_idx = 3

        if amz_cat == "Books" and amz_sp <= 250:
            ref_pct = 0.0
        else:
            ref_pct = AMAZON_REFERRAL_FEES[amz_cat][band_idx]
        ref_fee = round(amz_sp * (ref_pct / 100.0), 2)

        easy_closing = [2.0, 23.0, 48.0, 79.0]
        self_closing = [20.0, 26.0, 51.0, 101.0]
        closing_fee = easy_closing[band_idx] if amz_ship_mode == "Easy Ship" else self_closing[band_idx]

        amz_fees_base = round(ref_fee + closing_fee + amz_ship_cost, 2)
        gst_on_fees = round(amz_fees_base * 0.18, 2)
        total_amz_deduction = round(amz_fees_base + gst_on_fees, 2)

        prod_taxable = round(amz_sp / (1.0 + (amz_gst_slab / 100.0)), 2) if amz_gst_slab > 0 else amz_sp
        prod_gst_amt = round(amz_sp - prod_taxable, 2)
        bank_settlement = round(amz_sp - total_amz_deduction, 2)
        net_profit = round(bank_settlement - amz_buy - amz_pack - amz_rto_buf - prod_gst_amt, 2)
        profit_margin_pct = round((net_profit / amz_sp) * 100.0, 1) if amz_sp > 0 else 0.0
        profit_color = "#10b981" if net_profit >= 0 else "#ef4444"

        with ac2:
            st.markdown(f"""
            <div class="b-section-box" style="border:1.5px solid #c7d2fe;">
                <div style="font-size:12px; font-weight:700; color:#4f46e5;">AMAZON INDIA REAL NET PROFIT (AFTER RETURN BUFFER)</div>
                <div style="font-size:32px; font-weight:800; color:{profit_color}; margin:8px 0;">
                    ₹{net_profit:,.2f} <span style="font-size:14px; color:#64748b;">({profit_margin_pct}% Margin)</span>
                </div>
                <hr style="margin:10px 0;">
                <div style="font-size:13px; line-height:1.8;">
                    <b>Referral Fee ({ref_pct}%):</b> ₹{ref_fee:,.2f}<br>
                    <b>Closing Fee ({amz_ship_mode}):</b> ₹{closing_fee:,.2f}<br>
                    <b>Shipping / Weight Fee:</b> ₹{amz_ship_cost:,.2f}<br>
                    <b>Return / RTO Buffer:</b> ₹{amz_rto_buf:,.2f}<br>
                    <b>18% GST on Amazon Fees (ITC):</b> ₹{gst_on_fees:,.2f}<br>
                    <b>Total Amazon Deduction:</b> <span style="color:#dc2626; font-weight:700;">₹{total_amz_deduction:,.2f}</span><br>
                    <b>Est. Bank Settlement:</b> <span style="color:#2563eb; font-weight:700;">₹{bank_settlement:,.2f}</span><br>
                    <b>Product GST ({amz_gst_slab}%):</b> ₹{prod_gst_amt:,.2f} (Taxable: ₹{prod_taxable:,.2f})
                </div>
            </div>
            """, unsafe_allow_html=True)

            if st.button("💾 Save Amazon Product to Google Sheet Catalog", type="primary", key="save_amz_cat"):
                amz_mrp = max(round(amz_sp * 2), 299)
                new_amz_c = pd.DataFrame([{
                    "SKU": amz_sku,
                    "Product_Name": f"{amz_name} (Amazon)",
                    "Buy_Cost": amz_buy,
                    "Packaging_Cost": amz_pack,
                    "Platform_Fee": round(total_amz_deduction + amz_rto_buf, 2),
                    "Profit_Margin": net_profit,
                    "Selling_Price": amz_sp,
                    "Suggested_MRP": amz_mrp,
                    "GST_Rate": amz_gst_slab,
                    "Net_Weight_g": 50
                }])
                updated_c = pd.concat([cat_df, new_amz_c], ignore_index=True)
                conn.update(worksheet="Catalog", data=updated_c)
                st.session_state.cat_df = updated_c
                st.success("Amazon Product Saved to Catalog!")
                st.rerun()

    with p_tab2:
        st.caption("Flipkart Seller Commission, Fixed Fee, Collection Fee, Shipping Fee, Return/RTO Buffer, 18% GST on Fees & Real Net Profit.")
        FLIPKART_COMM_DEFAULTS = {
            "Fashion Jewellery": 18.0,
            "Clothing & Apparel": 14.0,
            "Footwear": 12.0,
            "Watches": 14.0,
            "Beauty & Cosmetics": 10.0,
            "Home & Kitchen": 12.0,
            "Electronics": 7.0,
            "Mobile Accessories": 15.0,
            "Books": 8.0,
            "Toys & Games": 9.0,
            "Other": 12.0,
        }

        fc1, fc2 = st.columns([5, 5])
        with fc1:
            fk_sku = st.text_input("SKU Code", "GK-FK-001", key="fk_sku")
            fk_name = st.text_input("Product Name", "GK Collection Fashion Jewellery", key="fk_name")

            f_r0a, f_r0b = st.columns(2)
            fk_cat = f_r0a.selectbox("Flipkart Category", list(FLIPKART_COMM_DEFAULTS.keys()), index=0, key="fk_cat")
            fk_tier = f_r0b.selectbox("Seller Tier", ["Bronze", "Silver", "Gold"], index=0, key="fk_tier")

            f_r1, f_r2, f_r3 = st.columns(3)
            fk_sp = f_r1.number_input("Flipkart Selling Price (₹)", min_value=1.0, value=299.0, step=10.0, key="fk_sp")
            fk_comm_pct = f_r2.number_input("Commission (%)", min_value=0.0, max_value=50.0, value=float(FLIPKART_COMM_DEFAULTS[fk_cat]), step=0.5, key=f"fk_comm_{fk_cat}")
            fk_gst_slab = f_r3.selectbox("Product GST %", [0, 3, 5, 12, 18, 28], index=1, key="fk_gst")

            f_r4, f_r5 = st.columns(2)
            fk_pay_type = f_r4.radio("Order Payment Type", ["Prepaid (0% Collection)", "COD (2% Collection)"], horizontal=True, key="fk_pay")
            fk_zone = f_r5.selectbox("Shipping Zone (up to 500g)", ["Local (₹44)", "Zonal (₹51)", "National (₹65)"], index=2, key="fk_zone")

            default_fk_ship = 44.0 if "Local" in fk_zone else (51.0 if "Zonal" in fk_zone else 65.0)
            f_r6, f_r7, f_r8, f_r9 = st.columns(4)
            fk_buy = f_r6.number_input("Buy Cost (₹)", min_value=0.0, value=80.0, step=10.0, key="fk_buy")
            fk_pack = f_r7.number_input("Packaging (₹)", min_value=0.0, value=15.0, step=5.0, key="fk_pack")
            fk_ship_cost = f_r8.number_input("Shipping (₹)", min_value=0.0, value=default_fk_ship, step=5.0, key=f"fk_ship_{fk_zone}")
            fk_rto_buf = f_r9.number_input("Return/RTO Buffer (₹)", min_value=0.0, value=45.0, step=5.0, key="fk_rto")

        if fk_sp <= 300:
            fk_fixed_fee = 16.0 if fk_tier == "Bronze" else (14.0 if fk_tier == "Silver" else 13.0)
        elif fk_sp <= 500:
            fk_fixed_fee = 17.0 if fk_tier == "Bronze" else (15.0 if fk_tier == "Silver" else 13.0)
        elif fk_sp <= 1000:
            fk_fixed_fee = 36.0 if fk_tier == "Bronze" else (33.0 if fk_tier == "Silver" else 30.0)
        else:
            fk_fixed_fee = 67.0 if fk_tier == "Bronze" else (61.0 if fk_tier == "Silver" else 55.0)

        fk_comm_fee = round(fk_sp * (fk_comm_pct / 100.0), 2)
        fk_coll_pct = 2.0 if "COD" in fk_pay_type else 0.0
        fk_coll_fee = round(fk_sp * (fk_coll_pct / 100.0), 2)

        fk_fees_base = round(fk_comm_fee + fk_fixed_fee + fk_coll_fee + fk_ship_cost, 2)
        fk_gst_on_fees = round(fk_fees_base * 0.18, 2)
        fk_total_deduction = round(fk_fees_base + fk_gst_on_fees, 2)

        fk_taxable = round(fk_sp / (1.0 + (fk_gst_slab / 100.0)), 2) if fk_gst_slab > 0 else fk_sp
        fk_prod_gst = round(fk_sp - fk_taxable, 2)
        fk_settlement = round(fk_sp - fk_total_deduction, 2)
        fk_net_profit = round(fk_settlement - fk_buy - fk_pack - fk_rto_buf - fk_prod_gst, 2)
        fk_margin_pct = round((fk_net_profit / fk_sp) * 100.0, 1) if fk_sp > 0 else 0.0
        fk_profit_color = "#10b981" if fk_net_profit >= 0 else "#ef4444"

        with fc2:
            st.markdown(f"""
            <div class="b-section-box" style="border:1.5px solid #fde047; background:#fefce8;">
                <div style="font-size:12px; font-weight:700; color:#854d0e;">FLIPKART REAL NET PROFIT (AFTER RETURN BUFFER)</div>
                <div style="font-size:32px; font-weight:800; color:{fk_profit_color}; margin:8px 0;">
                    ₹{fk_net_profit:,.2f} <span style="font-size:14px; color:#64748b;">({fk_margin_pct}% Margin)</span>
                </div>
                <hr style="margin:10px 0;">
                <div style="font-size:13px; line-height:1.8;">
                    <b>Commission ({fk_comm_pct}%):</b> ₹{fk_comm_fee:,.2f}<br>
                    <b>Fixed Fee ({fk_tier} Tier):</b> ₹{fk_fixed_fee:,.2f}<br>
                    <b>Collection Fee ({fk_coll_pct}%):</b> ₹{fk_coll_fee:,.2f}<br>
                    <b>Shipping Fee:</b> ₹{fk_ship_cost:,.2f}<br>
                    <b>Return / RTO Buffer:</b> ₹{fk_rto_buf:,.2f}<br>
                    <b>18% GST on Flipkart Fees (ITC):</b> ₹{fk_gst_on_fees:,.2f}<br>
                    <b>Total Flipkart Deduction:</b> <span style="color:#dc2626; font-weight:700;">₹{fk_total_deduction:,.2f}</span><br>
                    <b>Est. Bank Settlement:</b> <span style="color:#2563eb; font-weight:700;">₹{fk_settlement:,.2f}</span><br>
                    <b>Product GST ({fk_gst_slab}%):</b> ₹{fk_prod_gst:,.2f} (Taxable: ₹{fk_taxable:,.2f})
                </div>
            </div>
            """, unsafe_allow_html=True)

            if st.button("💾 Save Flipkart Product to Google Sheet Catalog", type="primary", key="save_fk_cat"):
                fk_mrp = max(round(fk_sp * 2), 299)
                new_fk_c = pd.DataFrame([{
                    "SKU": fk_sku,
                    "Product_Name": f"{fk_name} (Flipkart)",
                    "Buy_Cost": fk_buy,
                    "Packaging_Cost": fk_pack,
                    "Platform_Fee": round(fk_total_deduction + fk_rto_buf, 2),
                    "Profit_Margin": fk_net_profit,
                    "Selling_Price": fk_sp,
                    "Suggested_MRP": fk_mrp,
                    "GST_Rate": fk_gst_slab,
                    "Net_Weight_g": 50
                }])
                updated_c = pd.concat([cat_df, new_fk_c], ignore_index=True)
                conn.update(worksheet="Catalog", data=updated_c)
                st.session_state.cat_df = updated_c
                st.success("Flipkart Product Saved to Catalog!")
                st.rerun()

    with p_tab3:
        c1, c2 = st.columns(2)
        with c1:
            sku = st.text_input("SKU Code", "GK-BR-001")
            prod_name = st.text_input("Product Name", "GK Collection Gold-Plated Bracelet")
            buy_cost = st.number_input("Wholesale Buy Cost (₹)", value=50.0)
            pack_cost = st.number_input("Packaging Cost (₹)", value=10.0)
            ship_fee = st.number_input("Shipping / Platform Fee (₹)", value=55.0)
            rto_buf = st.number_input("Return / RTO Buffer (₹)", min_value=0.0, value=45.0, step=5.0, key="msh_rto")
            profit = st.number_input("Target Net Profit (₹)", value=50.0)
            gst_slab = st.selectbox("GST %", [3, 5, 12, 18], index=0)
        with c2:
            sp = round(buy_cost + pack_cost + ship_fee + rto_buf + profit)
            mrp = max(sp * 2, 299)
            tx = round(sp / (1 + (gst_slab / 100)), 2)
            st.markdown(f"""
            <div class="b-section-box">
                <div style="font-size:12px; font-weight:700; color:#4f46e5;">CALCULATED MEESHO / STANDARD SELLING PRICE (INCL. RETURN BUFFER)</div>
                <div style="font-size:34px; font-weight:800; margin:10px 0;">₹{sp} <span style="font-size:14px; color:#10b981;">(GST Inclusive)</span></div>
                <p><b>Return/RTO Buffer:</b> ₹{rto_buf:,.2f} | <b>Suggested MRP:</b> ₹{mrp} | <b>Taxable:</b> ₹{tx} | <b>GST ({gst_slab}%):</b> ₹{round(sp-tx, 2)}</p>
            </div>
            """, unsafe_allow_html=True)
            if st.button("💾 Save Product to Google Sheet Catalog", type="primary"):
                new_c = pd.DataFrame([{"SKU": sku, "Product_Name": prod_name, "Buy_Cost": buy_cost, "Packaging_Cost": pack_cost, "Platform_Fee": round(ship_fee + rto_buf, 2), "Profit_Margin": profit, "Selling_Price": sp, "Suggested_MRP": mrp, "GST_Rate": gst_slab, "Net_Weight_g": 50}])
                updated_c = pd.concat([cat_df, new_c], ignore_index=True)
                conn.update(worksheet="Catalog", data=updated_c)
                st.session_state.cat_df = updated_c
                st.success("Saved to Catalog!")
                st.rerun()

    st.markdown("#### Saved Product Catalog")
    st.dataframe(cat_df, use_container_width=True)

elif current_page == "Saved Reports":
    st.markdown("## 🗂️ Saved GST Reports")
    if not st.session_state.saved_reports:
        st.markdown('<div class="empty-state-box">No saved reports yet. Click Analyze on GSTR-1 to save a report snapshot.</div>', unsafe_allow_html=True)
    else:
        st.dataframe(pd.DataFrame(st.session_state.saved_reports)[["Type", "Period", "Generated_On"]], use_container_width=True)

elif current_page == "Parties":
    st.markdown("## 👥 Parties (Customers & Vendors Directory)")
    st.dataframe(pd.DataFrame(st.session_state.parties_list), use_container_width=True)

elif current_page == "Connections":
    st.markdown("## 🤝 Marketplace & Database Connections")
    st.markdown('<div class="b-section-box">', unsafe_allow_html=True)
    st.checkbox("✅ Google Sheets Live Database (`GK_Collection_DB`)", value=True)
    st.checkbox("✅ Auto Monthly GST Summary Tab (`Monthly_GST_Summary`)", value=True)
    st.checkbox("✅ Account Profile Sync Tab (`Profile`)", value=True)
    st.checkbox("✅ PDL Royalty GST Tax Invoice Generator (18% IGST)", value=True)
    st.checkbox("✅ Monthly Rent Self-Invoice Generator (18% RCM)", value=True)
    st.checkbox("✅ Meesho Supplier B2C Excel/CSV Parser", value=True)
    st.checkbox("✅ Amazon Seller Central MTR B2C Parser", value=True)
    st.checkbox("✅ Flipkart Seller Hub Tax Report Parser", value=True)
    st.markdown('</div>', unsafe_allow_html=True)

elif current_page == "Chat":
    st.markdown("## 💬 GK FinDesk AI Tax & E-Commerce Assistant")
    for msg in st.session_state.chat_history:
        st.chat_message(msg["role"]).write(msg["text"])
    q = st.chat_input("Ask about GSTR-1 JSON, HSN/SAC codes, Rent RCM, or PDL Royalty GST...")
    if q:
        st.session_state.chat_history.append({"role": "user", "text": q})
        reply = "Music royalty (PDL) uses SAC 997332 (18% IGST). Commercial rent from an unregistered landlord uses SAC 997212 (18% RCM), with eligible ITC claimed in GSTR-3B Table 4(A)(3)."
        st.session_state.chat_history.append({"role": "assistant", "text": reply})
        st.rerun()

elif current_page in ["Sales Reports", "Tax Reports", "Billing", "Revenue - Sources", "Revenue - Reports", "Revenue - AI Summary"]:
    st.markdown(f"## 📈 {current_page}")
    st.write("**Monthly GST Summary (Auto-Calculated)**")
    st.dataframe(build_monthly_gst_summary(sales_df), use_container_width=True, hide_index=True)
    st.write("**Channel-Wise Revenue & Tax Breakdown**")
    st.dataframe(sales_df, use_container_width=True)

elif current_page == "Account Profile":
    ap_h1, ap_h2 = st.columns([8, 2])
    with ap_h1:
        st.markdown("## 👤 Account Profile & Login Details")
        st.caption("Set or update your profile photo, name, Login ID, and password here — all changes sync to your Google Sheet ('Profile' tab).")
    with ap_h2:
        if st.button("← Back to Dashboard", use_container_width=True, key="ap_back_dash"):
            st.session_state.page = "Dashboard"
            st.rerun()

    prof_flash = st.session_state.pop("profile_flash_msg", None)
    if prof_flash:
        if prof_flash[0] == "success":
            st.success(f"✅ {prof_flash[1]}")
        elif prof_flash[0] == "warning":
            st.warning(f"⚠️ {prof_flash[1]}")
        else:
            st.error(prof_flash[1])

    prof = st.session_state.account_profile
    acc_complete = bool(str(prof.get("full_name", "")).strip() and str(prof.get("login_id", "")).strip())
    has_pwd = bool(str(prof.get("password_hash", "")).strip())
    pwd_badge = "🔒 Login Lock: ACTIVE" if has_pwd else "🔓 Login Lock: OFF (Set password below)"
    sync_badge_cls = "gst-badge-filed" if prof.get("synced") else "gst-badge-pending"
    sync_badge_txt = f"☁️ Synced ({prof.get('updated_on') or 'Sheet'})" if prof.get("synced") else "● Not Synced to Sheet"
    photo_preview_html = (
        f'<img src="{photo_data_uri(prof["photo_b64"])}" style="width:74px; height:74px; border-radius:50%; object-fit:cover; border:3px solid #4f46e5;" />'
        if prof.get("photo_b64")
        else '<div style="width:74px; height:74px; border-radius:50%; background:linear-gradient(135deg,#4f46e5,#7c3aed); color:#fff; display:flex; align-items:center; justify-content:center; font-size:30px; font-weight:800;">👤</div>'
    )
    prof_card_html = (
        '<div class="b-section-box" style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px; border:1.5px solid #c7d2fe;">'
        '<div style="display:flex; align-items:center; gap:16px;">'
        f'{photo_preview_html}'
        '<div>'
        f'<div style="font-size:20px; font-weight:800; color:#0f172a;">{html.escape(str(prof.get("full_name", "") or "Your Name"))}</div>'
        f'<div style="font-size:13px; color:#475569; margin-top:2px;"><b>Login ID:</b> {html.escape(str(prof.get("login_id", "") or "Not set"))} &nbsp;|&nbsp; <b>Mob:</b> {html.escape(str(prof.get("phone", "") or "—"))}</div>'
        '</div>'
        '</div>'
        '<div style="display:flex; gap:8px; flex-wrap:wrap;">'
        f'<span class="gst-badge-filed">{"✓ Account Active" if acc_complete else "○ Incomplete"}</span>'
        f'<span class="gst-hdr-badge">{pwd_badge}</span>'
        f'<span class="{sync_badge_cls}">{sync_badge_txt}</span>'
        '</div>'
        '</div>'
    )
    st.markdown(prof_card_html, unsafe_allow_html=True)

    ap_c1, ap_c2 = st.columns([4, 6])
    with ap_c1:
        st.markdown('<div class="b-section-box">', unsafe_allow_html=True)
        st.markdown("#### 🖼️ Profile Photo")
        up_photo = st.file_uploader("Upload Profile Photo (PNG / JPG)", type=["png", "jpg", "jpeg"], key="acc_photo_up")
        if up_photo is not None:
            photo_sig = f"{up_photo.name}_{up_photo.size}"
            if st.session_state.get("_last_acc_photo_sig") != photo_sig:
                st.session_state._last_acc_photo_sig = photo_sig
                st.session_state.account_profile["photo_b64"] = compress_photo_to_b64(up_photo.getvalue())
                ok_p, msg_p = save_profile_to_sheet(st.session_state.account_profile)
                st.session_state.profile_flash_msg = ("success" if ok_p else "warning", msg_p)
                st.rerun()
        if prof.get("photo_b64"):
            if st.button("🗑️ Remove Photo", use_container_width=True, key="rm_acc_photo"):
                st.session_state.account_profile["photo_b64"] = ""
                st.session_state._last_acc_photo_sig = None
                ok_p, msg_p = save_profile_to_sheet(st.session_state.account_profile)
                st.session_state.profile_flash_msg = ("success" if ok_p else "warning", "Profile photo removed & Google Sheet updated." if ok_p else msg_p)
                st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

    with ap_c2:
        st.markdown('<div class="b-section-box">', unsafe_allow_html=True)
        st.markdown("#### 🔐 Account Details (ID & Password → Google Sheet)")
        pwd_placeholder = "Leave blank to keep saved password" if has_pwd else "Enter new password / PIN"
        with st.form("account_profile_form"):
            f_name = st.text_input("Full Name *", value=prof.get("full_name", ""))
            f_login = st.text_input("Login ID / Email *", value=prof.get("login_id", ""))
            f_phone = st.text_input("Mobile Number", value=prof.get("phone", ""))
            p1, p2 = st.columns(2)
            f_pwd = p1.text_input("New Password / PIN", value="", type="password", placeholder=pwd_placeholder)
            f_pwd2 = p2.text_input("Confirm Password / PIN", value="", type="password", placeholder=pwd_placeholder)
            if st.form_submit_button("💾 Save Profile (ID & Password) to Google Sheets", type="primary", use_container_width=True):
                if not f_name.strip() or not f_login.strip():
                    st.warning("Full Name and Login ID are required.")
                elif f_pwd != f_pwd2:
                    st.error("Password and Confirm Password do not match.")
                else:
                    updated_prof = dict(st.session_state.account_profile)
                    updated_prof["full_name"] = f_name.strip()
                    updated_prof["login_id"] = f_login.strip()
                    updated_prof["phone"] = f_phone.strip()
                    if f_pwd.strip():
                        updated_prof["password_hash"] = hash_password(f_pwd)
                    st.session_state.account_profile = updated_prof
                    st.session_state.is_authenticated = True
                    ok_s, msg_s = save_profile_to_sheet(updated_prof)
                    st.session_state.profile_flash_msg = ("success" if ok_s else "warning", msg_s)
                    st.rerun()
        st.caption("🔒 Security: Your password is stored securely as a SHA-256 hash (`Password_Hash`) in the Google Sheet (`Profile` tab). Saving a password automatically activates the Login Lock Screen on startup.")
        if has_pwd:
            if st.button("🔒 Lock App Now (Test Login Screen)", use_container_width=True, key="ap_test_lock_btn"):
                st.session_state.is_authenticated = False
                st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

elif current_page == "My Businesses":
    mb_h1, mb_h2 = st.columns([8, 2])
    with mb_h1:
        st.markdown("## 🏢 My Businesses & Branches Manager")
        st.caption("Add, edit, and manage all your businesses (GK Maina Music, GK Collection, or new ventures) here.")
    with mb_h2:
        if st.button("← Back to Dashboard", use_container_width=True, key="mb_back_dash"):
            st.session_state.page = "Dashboard"
            st.rerun()

    biz_list = st.session_state.businesses_profiles
    if biz_list:
        cols_per_row = 2
        for i in range(0, len(biz_list), cols_per_row):
            row_cols = st.columns(cols_per_row)
            for j, col in enumerate(row_cols):
                idx = i + j
                if idx >= len(biz_list):
                    break
                b = biz_list[idx]
                is_default_biz = (b["Name"] == st.session_state.biz_name)
                b_sales = filter_df_by_business(sales_df, b["Name"], kind="sales")
                b_inv_cnt = len(b_sales)
                b_rev = float(pd.to_numeric(b_sales["Total"], errors="coerce").sum()) if not b_sales.empty else 0.0
                def_badge = '<span class="gst-badge-filed">⭐ Default Business</span>' if is_default_biz else '<span class="gst-hdr-badge">Active</span>'
                with col:
                    card_html = (
                        '<div class="b-section-box" style="border:1.5px solid #c7d2fe; margin-bottom:10px;">'
                        '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">'
                        f'<div style="font-size:17px; font-weight:800; color:#1e1b4b;">🏢 {html.escape(b["Name"])}</div>'
                        f'{def_badge}'
                        '</div>'
                        f'<div style="font-size:12px; font-weight:700; color:#4f46e5; margin:4px 0 8px 0;">{html.escape(b.get("Type", ""))} • {html.escape(b.get("City", ""))}</div>'
                        f'<div style="font-size:12px; color:#475569; line-height:1.6;">'
                        f'<b>GSTIN:</b> {html.escape(b.get("GSTIN", "—"))}<br>'
                        f'<b>Address:</b> {html.escape(b.get("Address", "—"))}<br>'
                        f'<b>Contact:</b> {html.escape(b.get("Email", "—"))} | {html.escape(b.get("Phone", "—"))}'
                        '</div>'
                        '<div style="margin-top:10px; padding-top:10px; border-top:1px solid #f1f5f9; display:flex; justify-content:space-between; font-size:12.5px; font-weight:800;">'
                        f'<span style="color:#312e81;">Invoices: {b_inv_cnt}</span>'
                        f'<span style="color:#047857;">Total Invoiced: ₹{b_rev:,.2f}</span>'
                        '</div>'
                        '</div>'
                    )
                    st.markdown(card_html, unsafe_allow_html=True)
                    ba1, ba2, ba3 = st.columns([4, 4, 2])
                    with ba1:
                        if st.button("📊 Open Dashboard", key=f"mb_open_{idx}", use_container_width=True):
                            st.session_state.selected_dash_biz = b["Name"]
                            st.session_state.page = "Dashboard"
                            st.rerun()
                    with ba2:
                        if st.button("⭐ Set Default", key=f"mb_def_{idx}", use_container_width=True, disabled=is_default_biz):
                            st.session_state.biz_name = b["Name"]
                            st.session_state.user_gstin = b.get("GSTIN", st.session_state.user_gstin)
                            st.session_state.biz_address = b.get("Address", st.session_state.biz_address)
                            if b.get("Branch_Address"):
                                st.session_state.additional_biz_address = b["Branch_Address"]
                            st.session_state.biz_email = b.get("Email", st.session_state.biz_email)
                            st.session_state.biz_phone = b.get("Phone", st.session_state.biz_phone)
                            st.success(f"✅ {b['Name']} is now set as your default business!")
                            st.rerun()
                    with ba3:
                        if len(biz_list) > 1:
                            if st.button("🗑️", key=f"mb_del_{idx}", use_container_width=True, help="Remove business"):
                                removed_name = b["Name"]
                                st.session_state.businesses_profiles.pop(idx)
                                if st.session_state.selected_dash_biz == removed_name:
                                    st.session_state.selected_dash_biz = "All Businesses"
                                if st.session_state.biz_name == removed_name and st.session_state.businesses_profiles:
                                    st.session_state.biz_name = st.session_state.businesses_profiles[0]["Name"]
                                st.rerun()

    st.markdown("<br>", unsafe_allow_html=True)
    mb_tab1, mb_tab2 = st.tabs(["➕ Add New Business", "✏️ Edit Existing Business"])
    with mb_tab1:
        st.markdown('<div class="b-section-box">', unsafe_allow_html=True)
        with st.form("add_new_business_form"):
            nb1, nb2, nb3 = st.columns(3)
            nb_name = nb1.text_input("Business Name *", placeholder="e.g. LumiAssam / GK Studio")
            nb_type = nb2.selectbox("Business Type", [
                "Music Label / PDL Royalty",
                "E-Commerce (Meesho / Amazon / Flipkart)",
                "Manufacturing / Branded Products",
                "Retail / Wholesale Shop",
                "Services / Agency"
            ])
            nb_city = nb3.text_input("City / Branch *", value="Guwahati")
            nb4, nb5, nb6 = st.columns(3)
            nb_gstin = nb4.text_input("GSTIN", value=st.session_state.user_gstin)
            nb_email = nb5.text_input("Business Email", value=st.session_state.biz_email)
            nb_phone = nb6.text_input("Mobile Number", value=st.session_state.biz_phone)
            nb_addr = st.text_input("Business Address *", value=st.session_state.additional_biz_address)

            if st.form_submit_button("✅ Add Business", type="primary"):
                if not nb_name.strip():
                    st.warning("Please enter Business Name.")
                elif any(x["Name"].lower() == nb_name.strip().lower() for x in st.session_state.businesses_profiles):
                    st.warning("This business name already exists.")
                else:
                    st.session_state.businesses_profiles.append({
                        "Name": nb_name.strip(),
                        "Type": nb_type,
                        "City": nb_city.strip() or "Assam",
                        "GSTIN": nb_gstin.strip(),
                        "Address": nb_addr.strip(),
                        "Branch_Address": "",
                        "Email": nb_email.strip(),
                        "Phone": nb_phone.strip()
                    })
                    st.success(f"✅ '{nb_name.strip()}' added! It is now available in the Dashboard business dropdown.")
                    st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

    with mb_tab2:
        if biz_list:
            edit_names = [b["Name"] for b in biz_list]
            sel_edit_name = st.selectbox("Select Business to Edit", edit_names, key="mb_edit_sel")
            e_idx = edit_names.index(sel_edit_name)
            eb = biz_list[e_idx]
            st.markdown('<div class="b-section-box">', unsafe_allow_html=True)
            with st.form("edit_business_form"):
                ec1, ec2, ec3 = st.columns(3)
                e_name = ec1.text_input("Business Name *", value=eb["Name"])
                e_type = ec2.text_input("Business Type", value=eb.get("Type", ""))
                e_city = ec3.text_input("City / Branch", value=eb.get("City", ""))
                ec4, ec5, ec6 = st.columns(3)
                e_gstin = ec4.text_input("GSTIN", value=eb.get("GSTIN", ""))
                e_email = ec5.text_input("Email", value=eb.get("Email", ""))
                e_phone = ec6.text_input("Phone", value=eb.get("Phone", ""))
                e_addr = st.text_input("Principal Address", value=eb.get("Address", ""))
                e_branch = st.text_input("Additional Branch Address (Optional)", value=eb.get("Branch_Address", ""))
                if st.form_submit_button("💾 Save Business Changes", type="primary"):
                    st.session_state.businesses_profiles[e_idx] = {
                        "Name": e_name.strip() or eb["Name"],
                        "Type": e_type.strip(),
                        "City": e_city.strip(),
                        "GSTIN": e_gstin.strip(),
                        "Address": e_addr.strip(),
                        "Branch_Address": e_branch.strip(),
                        "Email": e_email.strip(),
                        "Phone": e_phone.strip()
                    }
                    if eb["Name"] == st.session_state.biz_name:
                        st.session_state.biz_name = e_name.strip() or eb["Name"]
                        st.session_state.user_gstin = e_gstin.strip()
                        st.session_state.biz_address = e_addr.strip()
                        if e_branch.strip():
                            st.session_state.additional_biz_address = e_branch.strip()
                        st.session_state.biz_email = e_email.strip()
                        st.session_state.biz_phone = e_phone.strip()
                    st.success("✅ Business details updated!")
                    st.rerun()
            st.markdown('</div>', unsafe_allow_html=True)

elif current_page == "Settings":
    st.markdown("## ⚙️ Business & GST Settings")
    st.session_state.biz_name = st.text_input("Legal / Trade Business Name", value=st.session_state.biz_name)
    st.session_state.user_gstin = st.text_input("Registered GSTIN (Assam - 18)", value=st.session_state.user_gstin)
    st.session_state.biz_address = st.text_input("Principal Place of Business (GST Registered)", value=st.session_state.biz_address)
    st.session_state.biz_email = st.text_input("Business Email", value=st.session_state.biz_email)
    st.session_state.biz_phone = st.text_input("Business Mobile", value=st.session_state.biz_phone)
    st.session_state.additional_biz_address = st.text_input("Additional Place of Business (Courier Pickup / Guwahati)", value=st.session_state.additional_biz_address)
    st.session_state.landlord_name = st.text_input("Landlord Name (Guwahati Premises)", value=st.session_state.landlord_name)
    if st.button("Save Settings", type="primary"):
        st.success("Business profile updated across all GST returns & invoices!")
        st.rerun()
