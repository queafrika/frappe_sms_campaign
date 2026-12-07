import frappe;
from frappe.core.doctype.sms_settings.sms_settings import send_sms
from frappe.utils.safe_exec import get_safe_globals

def outgoing_email_configured():
    """
    True when frappe can resolve an outgoing Email Account.

    Same lookup frappe.sendmail performs, minus the throw, so campaigns can be
    skipped instead of failing with "Please setup default outgoing Email
    Account from Tools > Email Account".
    """
    from frappe.email.doctype.email_account.email_account import EmailAccount

    try:
        return bool(EmailAccount.find_outgoing())
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Outgoing email account lookup failed")
        return False


def client_contacts(customer):
    """Everyone on a client with their numbers, email and notification choices."""
    if not customer:
        return []
    has = lambda col: frappe.db.has_column("Contact", col)
    pick = lambda col, default: f"ifnull(c.{col}, {default})" if has(col) else str(default)
    return frappe.db.sql(f"""
        select c.mobile_no, c.phone, c.email_id,
               {pick('is_signatory', 0)} as is_signatory,
               {pick('send_sms', 1)} as send_sms, {pick('send_email', 1)} as send_email,
               {pick('gets_updates', 0)} as gets_updates,
               ifnull(c.unsubscribed, 0) as unsubscribed
        from `tabContact` c
        join `tabDynamic Link` dl on dl.parent = c.name and dl.parenttype = 'Contact'
        where dl.link_doctype = 'Customer' and dl.link_name = %s
        order by c.creation""", customer, as_dict=True)


def signatories(customer):
    """A client's signatories and contacts set to get its updates, who haven't unsubscribed."""
    signers = [c for c in client_contacts(customer)
        if c.is_signatory or c.gets_updates or not frappe.db.has_column("Contact", "is_signatory")]
    return [c for c in signers if not c.unsubscribed]


def opted_out(customer, channel):
    """Numbers or emails on this client whose owner asked not to get this channel."""
    out = set()
    for c in client_contacts(customer):
        if c.unsubscribed or not (c.send_sms if channel == "sms" else c.send_email):
            if channel == "sms":
                out.update(p for p in (format_phone_number(c.mobile_no), format_phone_number(c.phone)) if p)
            elif c.email_id:
                out.add(c.email_id.strip().lower())
    return out


def all_signatories(query):
    return bool(query.get("send_to_all_signatories") and query.get("customer_field"))


def sms_numbers(query, row):
    """The row's number, plus every signatory's when the query sends to all signatories; each number once, opt-outs skipped."""
    numbers = [row.get(query.recepient_field)]
    customer = row.get(query.customer_field) if query.get("customer_field") else None
    if all_signatories(query):
        numbers += [s.mobile_no or s.phone for s in signatories(customer) if s.send_sms]
    blocked = opted_out(customer, "sms") if customer else set()
    out = []
    for number in numbers:
        phone = format_phone_number(number)
        if phone and phone not in out and phone not in blocked:
            out.append(phone)
    return out


def email_recipients(query, row, cc=None):
    """(to, cc): the row's email in To; with all signatories, the other signatories go in CC; opt-outs skipped."""
    to = row.get(query.recepient_field)
    cc = [e.strip() for e in (cc or []) if e and e.strip()]
    customer = row.get(query.customer_field) if query.get("customer_field") else None
    blocked = opted_out(customer, "email") if customer else set()
    if to and to.strip().lower() in blocked:
        to = None
    if all_signatories(query):
        emails = [s.email_id.strip() for s in signatories(customer) if s.email_id and s.send_email]
        emails = [e for e in emails if e.lower() not in blocked]
        if not to and emails:
            to = emails.pop(0)
        taken = {(to or "").lower(), *(e.lower() for e in cc)}
        for email in emails:
            if email.lower() not in taken:
                cc.append(email)
                taken.add(email.lower())
    return to, _without_repeats(to, cc)


def _without_repeats(to, cc):
    """CC without the To address and without the same address twice."""
    seen, out = {(to or "").strip().lower()}, []
    for email in cc:
        key = email.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(email.strip())
    return out


def send_sms_queued(query, parameters, template):

    data = frappe.db.sql(query.query, parameters, as_dict=True)
    for row in data:
        msg=frappe.render_template(template, get_context(row))
        # one SMS per number: the row's, plus each signatory's when the query asks for it
        for phone in sms_numbers(query, row):
            send_sms(receiver_list = [phone], msg = msg)
            frappe.db.commit()

def send_email_queued(query, parameters, template, subject, attachments):
    if not outgoing_email_configured():
        frappe.logger().warning(
            "Email campaign skipped — no outgoing Email Account configured"
        )
        return

    data = frappe.db.sql(query.query, parameters, as_dict=True)
    for row in data:
        email, cc = email_recipients(query, row)
        msg=frappe.render_template(template, get_context(row))
        subj = frappe.render_template(subject, get_context(row))

        attachs = []

        for att in attachments:
            if att.type == 'File':
                files = frappe.get_all("File", filters ={"file_url": row[att.file_url_field]})

                if len(files) > 0:
                    file = file[0]
                    file_doc = frappe.get_doc("File", file.name)


                    filename = file_doc.file_name

                    file_path = frappe.utils.get_site_path("", file_doc.file_url.lstrip("/"))
                    with open(file_path, "rb") as file_content:
                        attachs.append({"fcontent": file_content.read(), "fname": filename})
            else:
                attachs.append({frappe.attach_print(att.print_doctype, row[att.name_query_field], file_name=row[att.name_query_field])})

        
        
        if email:
            receiver_list = [email]
            frappe.sendmail(
                recipients=receiver_list,
                cc=cc,
                # every copy shows the real To and CC, so joint buyers see each other and Reply All reaches all
                expose_recipients="header",
                message=msg,
                subject=subj,
                attachments=attachs,
            )
            frappe.db.commit()


def format_phone_number(mobile_number):
    if mobile_number is None:
        return None

    mobile_number = mobile_number.replace(" ", "")
       
    if len(mobile_number) == 10:
        return "254" + mobile_number[1:]
    elif len(mobile_number) == 9:
        return "254" + mobile_number
    elif len(mobile_number) == 12:
        return "254" + mobile_number[3:]
    elif len(mobile_number) == 13:
        return "254" + mobile_number[4:]
    elif len(mobile_number) == 11:
        return "254" + mobile_number[2:]
    elif len(mobile_number) == 14:
        return "254" + mobile_number[5:]

    return None


def get_context(data):
	data["nowdate"] = frappe.utils.nowdate
	data["frappe"] = frappe._dict(utils=get_safe_globals().get("frappe").get("utils"))

	return data