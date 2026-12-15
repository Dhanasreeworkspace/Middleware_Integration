import json

import frappe
from frappe.utils import now_datetime

# @frappe.whitelist()
# def create_sales_order(data=None):
#     """Create a Customer if needed, then create a Sales Order.
#     """
#     if not data:
#         data = frappe.local.form_dict

#     data = frappe.parse_json(data)

#     customer = data.get("customer")
#     if not customer:
#         frappe.throw("Missing required field: customer")

#     if not frappe.db.exists("Customer", customer):
#         cust_doc = frappe.get_doc(
#             {
#                 "doctype": "Customer",
#                 "customer_name": customer,
#                 "customer_type": "Individual"
#             }
#         )
#         cust_doc.insert(ignore_permissions=True)
#         customer = cust_doc.name

#     items = data.get("items") or []
#     # Ensure items is a list of dicts
#     if isinstance(items, str):
#         try:
#             items = json.loads(items)
#         except Exception:
#             items = []

#     so_doc = frappe.get_doc(
#         {
#             "doctype": "Sales Order",
#             "customer": customer,
#             "transaction_date": data.get("transaction_date"),
#             "delivery_date": data.get("delivery_date"),
#             "sales_channel": data.get("sales_channel"),
#             "items": items,
#         }
#     )
#     so_doc.insert(ignore_permissions=True)

#     # frappe.db.commit()

#     return {"sales_order": so_doc.name, "customer": customer}


@frappe.whitelist()
def create_sales_order(data=None):
    """Create a Customer if needed, then create a Submitted Sales Order."""

    if frappe.db.get_single_value("Middleware External Settings", "enable_order_sync") == 0:
        return {"success": False, "message": "Order sync is disabled in Middleware External Settings."}

    if not data:
        data = frappe.local.form_dict

    # Build the payload string safely, whatever shape the request has
    try:
        data = frappe.parse_json(data)
        request_payload = json.dumps(data, indent=2, default=str)
    except Exception:
        request_payload = str(data)
    action = (
        data.get("action") or ""
    ).strip().lower() if isinstance(data, dict) else ""

    sync_log = frappe.get_doc({
        "doctype": "Middleware Sync Log",
        "event": action,
        "status": "Pending",
        "document_type": "Sales Order",
        "sync_type": "Single Document",
        "process_type": "Incoming",
        "request_payload": request_payload,
        "retry_count": 0
    })

    sync_log.insert(ignore_permissions=True)
    frappe.db.commit()  # persist the log so a later rollback can't remove it

    try:

        if not isinstance(data, dict):
            frappe.throw("Invalid payload: expected a JSON object.")

        order_details = data.get("order") or {}
        po_no = (
            data.get("po_no")
            or order_details.get("po_no")
            or order_details.get("order_number")
        )

        if action not in ("create", "update", "cancel"):
            frappe.throw("Invalid action. Allowed actions: create, update, cancel.")

        if not po_no:
            frappe.throw("Missing required field: order_number or po_no.")

        existing_so = frappe.db.get_value(
            "Sales Order",
            {"sales_channel_order_ref": po_no},
            "name",
            order_by="creation desc"
        )
        if action == "create" and existing_so:
            frappe.throw(f"Cannot create. Sales Order against {po_no} already exists")

        if action in ("update", "cancel") and not existing_so:
            frappe.throw(f"Cannot {action}. Sales Order {po_no} does not exist")

        if action == "cancel":
            so_doc = frappe.get_doc("Sales Order", existing_so)

            if so_doc.docstatus != 1:
                frappe.throw("Only submitted Sales Orders can be cancelled.")

            so_doc.cancel()

            response = {
                "success": True,
                "sales_order": so_doc.name,
                "message": f"Sales Order {action} successful"
            }

            sync_log.update({
                "document": so_doc.name,
                "status": "Success",
                "sync_time": now_datetime(),
                "response_message": json.dumps(response, indent=2)
            })
            sync_log.save(ignore_permissions=True)
            frappe.db.commit()
            return response

        customer_details = data.get("customer") or {}
        items_data = data.get("items") or []
        payment_details = data.get("payment") or {}
        delivery_address = data.get("delivery_address") or {}

        # Validate customer
        customer_id = customer_details.get("customer_id")
        customer_name = customer_details.get("customer_name")

        customer = customer_name or customer_id

        if not customer_id:
            frappe.throw("Missing required field: customer.customer_id")

        # if not customer_name:
        #     frappe.throw("Missing required field: customer.customer_name")

        existing_customer = frappe.db.get_value(
            "Customer",
            {"source_customer_id": customer_id},
            "name"
        )

        if existing_customer:
            customer = existing_customer
        else:
            cust_doc = frappe.get_doc(
                {
                    "doctype": "Customer",
                    'source': "Shopify",
                    "source_customer_id": customer_id,
                    "customer_name": customer_name or customer_id,
                    "customer_type": "Individual",
                    "customer_group": "Commercial"
                }
            )
            cust_doc.insert(ignore_permissions=True)
            customer = cust_doc.name

        # Validate items
        if not isinstance(items_data, list) or not items_data:
            frappe.throw("Order must contain at least one item.")

        sales_order_items = []

        for item in items_data:
            item_code = item.get("item_code")
            qty = item.get("quantity")
            rate = item.get("unit_price")

            if not item_code:
                frappe.throw("Missing item_code in order items.")

            if qty is None or qty <= 0:
                frappe.throw(f"Invalid quantity for item {item_code}.")

            if rate is None or rate < 0:
                frappe.throw(f"Invalid rate for item {item_code}.")

            warehouse_details = item.get("warehouse") or {}

            sales_order_items.append({
                "item_code": item_code,
                "qty": qty,
                "rate": rate,
                "delivery_date": (
                    order_details.get("delivery_date")
                    or data.get("delivery_date")
                ),
                "warehouse": warehouse_details.get("warehouse_name"),
                "line_item_id": item.get("line_item_id"),
                "external_product_id": item.get("item_id"),
                "barcode": item.get("barcode"),
                "image_url": item.get("image_url"),
                "is_installable": item.get("is_installable"),
                "installation_type": item.get("installation_type"),
                "installation_level": item.get("installation_level"),
                "product_tags": item.get("product_tags"),
                "gift_wrap": item.get("gift_wrap"),
                "gift_message": item.get("gift_message")
            })

        # Create Sales Order
        so_data = {
            "doctype": "Sales Order",
            "customer": customer,
            "transaction_date": (
                order_details.get("order_date")
                or data.get("transaction_date")
            ),
            "delivery_date": (
                order_details.get("delivery_date")
                or data.get("delivery_date")
            ),
            "sales_channel": (
                order_details.get("sales_channel")
                or data.get("sales_channel")
            ),
            # "set_warehouse": data.get("set_warehouse"),
            "sales_channel_order_ref": po_no,
            "sales_channel_order_status": order_details.get("status"),
            "payment_method": payment_details.get("payment_method"),
            "payment_status": payment_details.get("payment_status"),
            "notes": order_details.get("notes"),
            # Delivery Address Details
            "address_line_1": delivery_address.get("address_line_1"),
            "address_line_2": delivery_address.get("address_line_2"),
            "city": delivery_address.get("city"),
            "zone": delivery_address.get("zone"),
            "country": delivery_address.get("country"),
            "latitude": delivery_address.get("latitude"),
            "longitude": delivery_address.get("longitude"),
            "custom_contact_phone": delivery_address.get("contact_phone"),
            "custom_contact_email": delivery_address.get("contact_email"),      
            "items": sales_order_items
        }

        if action == "create":
            so_doc = frappe.get_doc(so_data)
            so_doc.insert(ignore_permissions=True)
            so_doc.submit()

        elif action == "update":
            old_so = frappe.get_doc("Sales Order", existing_so)

            if old_so.docstatus != 1:
                frappe.throw("Only submitted Sales Orders can be updated.")

            old_so.cancel()

            so_doc = frappe.copy_doc(old_so)
            so_doc.amended_from = old_so.name
            so_doc.update(so_data)
            so_doc.set("items", sales_order_items)
            so_doc.insert(ignore_permissions=True)
            so_doc.submit()

        else:
            frappe.throw("Invalid action.")

        response = {
            "success": True,
            "sales_order": so_doc.name,
            "customer": customer,
            "message": f"Sales Order {action} successful"
        }

        # Middleware: Update Sync Log after successful creation
        sync_log.document = so_doc.name
        sync_log.status = "Success"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = json.dumps(response, indent=2)
        sync_log.save(ignore_permissions=True)
        frappe.db.commit()
        return response

    except Exception:
        response_message = frappe.get_traceback()
        frappe.db.rollback()

        # Middleware: Mark Sync Log as Failed 
        sync_log.status = "Failed"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = response_message
        sync_log.save(ignore_permissions=True)
        frappe.db.commit()
        raise

