import py_compile

with open("app (9).py", "r", encoding="utf-8") as f:
    code = f.read()

# Normalize line endings to \n for reliable replacement
code = code.replace("\r\n", "\n")

# 1. Session state defaults for additional_biz_address and landlord_name
target_1 = '''if "biz_phone" not in st.session_state:
    st.session_state.biz_phone = "7002174148"'''

replacement_1 = '''if "biz_phone" not in st.session_state:
    st.session_state.biz_phone = "7002174148"
if "additional_biz_address" not in st.session_state:
    st.session_state.additional_biz_address = "C/o Birendra Kumar Das, Udaynagar, Azara, Guwahati, Kamrup Metropolitan, Assam - 781017"
if "landlord_name" not in st.session_state:
    st.session_state.landlord_name = "Birendra Kumar Das (S/o Late Nabin Chandra Das)"'''

assert target_1 in code, "target_1 not found"
code = code.replace(target_1, replacement_1, 1)

# 2. Rent Self-Invoice defaults
target_2 = '''        r_landlord = r5.text_input("Landlord Name (Unregistered) *", value="", placeholder="Enter Landlord Name")'''
replacement_2 = '''        r_landlord = r5.text_input("Landlord Name (Unregistered) *", value=st.session_state.landlord_name, placeholder="Enter Landlord Name")'''
assert target_2 in code, "target_2 not found"
code = code.replace(target_2, replacement_2, 1)

target_3 = '''        r_landlord_addr = r8.text_input("Rented Premises Address *", value="Guwahati, Kamrup Metro, Assam")'''
replacement_3 = '''        r_landlord_addr = r8.text_input("Rented Premises Address *", value=st.session_state.additional_biz_address)'''
assert target_3 in code, "target_3 not found"
code = code.replace(target_3, replacement_3, 1)

# 3. Create Invoice Shipping Address default
target_4 = '''                sh1.text_input("Shipping Address", "Guwahati, Assam")'''
replacement_4 = '''                sh1.text_input("Shipping Address", st.session_state.additional_biz_address)'''
assert target_4 in code, "target_4 not found"
code = code.replace(target_4, replacement_4, 1)

# 4. Settings page Additional Place of Business & Landlord Name
target_5 = '''    st.text_input("Additional Place of Business (Courier Pickup)", value="Guwahati, Assam (Amendment Pending)")'''
replacement_5 = '''    st.session_state.additional_biz_address = st.text_input("Additional Place of Business (Courier Pickup / Guwahati)", value=st.session_state.additional_biz_address)
    st.session_state.landlord_name = st.text_input("Landlord Name (Guwahati Premises)", value=st.session_state.landlord_name)'''
assert target_5 in code, "target_5 not found"
code = code.replace(target_5, replacement_5, 1)

with open("app.py", "w", encoding="utf-8") as f:
    f.write(code)

py_compile.compile("app.py", doraise=True)
print("Successfully updated and compiled app.py!")
