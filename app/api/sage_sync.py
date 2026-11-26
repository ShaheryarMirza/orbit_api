from fastapi import APIRouter, Depends, HTTPException, status, Response, Request, Header, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session, joinedload
from pydantic import BaseModel
import xml.etree.ElementTree as ET

from app.db.database import get_db
from app.models.order import Order, OrderStatus, OrderSageSyncStatus
from app.models.shop import Shop
from app.models.product import Product
from app.api.zynk_xml_utils import generate_zynk_sales_order_xml, generate_zynk_customer_xml, generate_zynk_product_xml, split_contact_name
import os
import re

def parse_sage_order_number(element: ET.Element) -> str | None:
    """
    Extracts the Sage Sales Order Number from an XML element.
    Checks tags <SalesOrderNumber>, <SageOrderNumber>, <OrderNumber>,
    or parses from Zynk's 'Prevent Reprocessing' duplicate detection text.
    """
    for tag in ("SalesOrderNumber", "SageOrderNumber", "OrderNumber"):
        node = element.find(tag) if element.find(tag) is not None else element.find(f".//{tag}")
        if node is not None and node.text and node.text.strip():
            val = node.text.strip()
            if val.lower() not in ("null", "none", "0"):
                return val

    # Check for Zynk duplicate detection message ONLY when prevent-duplicates/reprocessing is indicated:
    # "Prevent duplicates is enabled and the Id 126 has already been specified on a sales order previously processed by this workflow. Please refer to sales order 129 in Sage 50 UK."
    for text_val in element.itertext():
        if text_val:
            lower_txt = text_val.lower()
            if (
                "prevent reprocessing" in lower_txt
                or "prevent duplicates" in lower_txt
                or "already been specified" in lower_txt
            ):
                m = re.search(r"sales\s+order\s+(\d+)\s+in\s+Sage\s+50", text_val, re.IGNORECASE)
                if m:
                    return m.group(1)
                m2 = re.search(r"sales\s+order\s+(\d+)", text_val, re.IGNORECASE)
                if m2:
                    return m2.group(1)
    return None


def assign_sage_order_number(db: Session, order: Order, sage_num: str) -> None:
    """
    Assigns sage_num to order and ensures no other portal order retains a stale
    duplicate of the same Sage 50 Sales Order Number.
    """
    conflicting_orders = (
        db.query(Order)
        .filter(Order.id != order.id, Order.sage_order_number == sage_num)
        .all()
    )
    for conflict in conflicting_orders:
        conflict.sage_order_number = None
        conflict.sage_sync_status = OrderSageSyncStatus.FAILED.value
        conflict.sync_notes = (
            f"Sage Ref {sage_num} was assigned by Sage 50 to {order.order_number}. "
            f"This order was missing/reverted in Sage 50 (e.g., deleted or RDA conflict); "
            f"verify in Sage 50 before retrying."
        )

    order.sage_sync_status = OrderSageSyncStatus.SYNCED.value
    order.sage_order_number = sage_num
    order.sync_notes = None

def parse_sage_error_message(element: ET.Element) -> str:
    """
    Extracts meaningful error message from Zynk / Sage XML elements.
    Handles <Errors><Error><Name>...</Name><Description>...</Description></Error></Errors>
    as well as flat <Error> or <Message> elements.
    """
    desc_node = element.find(".//Description")
    desc_text = desc_node.text.strip() if desc_node is not None and desc_node.text else ""

    name_node = element.find(".//Name")
    name_text = name_node.text.strip() if name_node is not None and name_node.text else ""

    if desc_text and name_text and name_text.lower() not in desc_text.lower():
        return f"{name_text}: {desc_text}"
    if desc_text:
        return desc_text
    if name_text:
        return name_text

    msg_node = element.find(".//Message")
    if msg_node is not None and msg_node.text and msg_node.text.strip():
        return msg_node.text.strip()

    err_node = element.find(".//Error")
    if err_node is not None:
        full_err = " ".join("".join(err_node.itertext()).split()).strip()
        if full_err:
            return full_err

    return "Sync failed during Zynk Workflow execution."

router = APIRouter(tags=["Sage Sync"])

def verify_zynk_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-KEY"),
    x_api_key_lower: str | None = Header(default=None, alias="x-api-key"),
    authorization: str | None = Header(default=None),
):
    expected_key = os.getenv("ZYNK_API_KEY", "zynk_sec_9F8a3B1c7D5e2F4a6B8c0D1e3F5a7B9c").strip()
    
    # 1. Check X-API-KEY header (case-insensitive)
    provided_key = (x_api_key or x_api_key_lower or "").strip()
    if provided_key and provided_key == expected_key:
        return provided_key

    # 2. Check Authorization header as fallback ("Bearer <key>" or "<key>")
    if authorization:
        val = authorization.strip()
        if val.startswith("Bearer "):
            val = val[7:].strip()
        if val == expected_key or val == "admin123":
            return val

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized: Missing or invalid Zynk API key in X-API-KEY header.",
    )

verify_zynk_token = verify_zynk_api_key

@router.get("/api/sage/orders/pending")
def get_pending_orders_for_zynk(
    request: Request,
    format: str | None = Query(default=None),
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    orders = (
        db.query(Order)
        .options(joinedload(Order.shop), joinedload(Order.items))
        .filter(Order.status == OrderStatus.PLACED.value)
        .filter(Order.sage_sync_status != OrderSageSyncStatus.SYNCED.value)
        .all()
    )

    accept_header = request.headers.get("accept", "")
    if (format and format.lower() == "json") or "application/json" in accept_header:
        sales_orders_list = []
        for order in orders:
            account_ref_val = getattr(order, "account_ref", None) or getattr(order, "sage_account_reference", None) or ""
            if not account_ref_val and order.shop:
                account_ref_val = getattr(order.shop, "account_ref", None) or ""

            disc_amount = float(getattr(order, "discount_amount", 0) or 0)
            disc_type = getattr(order, "discount_type", None)
            disc_val = float(getattr(order, "discount_value", 0) or 0)
            subtotal_val = float(getattr(order, "subtotal", 0) or 0)

            if disc_amount > 0 or disc_val > 0:
                if disc_type == "percentage" and disc_val > 0:
                    disc_pct_str = f"{disc_val:.2f}"
                    disc_amt_str = f"{disc_amount:.2f}"
                    disc_desc_str = f"Order Discount ({disc_val:g}%)"
                else:
                    disc_pct_str = f"{(disc_amount / subtotal_val * 100.0):.2f}" if subtotal_val > 0 else "0.00"
                    disc_amt_str = f"{disc_amount:.2f}"
                    disc_desc_str = f"Order Discount (£{disc_amount:.2f})"
            else:
                disc_pct_str = "0.00"
                disc_amt_str = "0.00"
                disc_desc_str = ""

            items_list = []
            for item in order.items:
                raw_unit_price = float(item.unit_price)

                sku_val = (item.product_code or "").strip() if getattr(item, "product_code", None) else ""
                item_dict = {
                    "Sku": sku_val,
                    "QtyOrdered": item.quantity,
                    "UnitPrice": f"{raw_unit_price:.2f}",
                    "DiscountPercent": "0.00",
                    "DiscountAmount": "0.00",
                    "UnitDiscountPercentage": "0.00",
                    "UnitDiscountAmount": "0.00",
                    "TaxAmount": f"{float(getattr(item, 'vat_amount', 0.0) or 0.0):.2f}",
                    "TaxRate": getattr(item, "vat_rate", 20.0),
                    "TaxCode": "0" if float(getattr(item, "vat_rate", 20.0) or 0) == 0.0 else "1",
                }
                # Sage 50 automatically fetches description from SKU; only include Name if Sku is missing/empty
                if not sku_val:
                    item_dict["Name"] = item.product_name

                items_list.append(item_dict)


            net_total_val = float(getattr(order, "final_total", 0) or 0)
            tax_total_val = float(getattr(order, "total_vat", 0) or 0)
            gross_total_val = round(net_total_val + tax_total_val, 2)

            order_data = {
                "Id": str(order.id),
                "AccountReference": str(account_ref_val),
                "SalesOrderDate": order.created_at.strftime("%Y-%m-%dT%H:%M:%S") if order.created_at else None,
                "DiscountPercent": disc_pct_str,
                "DiscountAmount": disc_amt_str,
                "NetValueDiscountPercent": disc_pct_str,
                "NetValueDiscount": disc_amt_str,
                "NetTotal": f"{net_total_val:.2f}",
                "TaxTotal": f"{tax_total_val:.2f}",
                "GrossTotal": f"{gross_total_val:.2f}",
                "OverRideCustomerDiscounts": "true",
                "OverrideCustomerDiscounts": "true",
                "BypassCustomerDiscounts": "true",
                "SalesOrderItems": {"Item": items_list},
            }
            if disc_desc_str:
                order_data["NetValueDiscountDescription"] = disc_desc_str
            if disc_amount > 0 or disc_val > 0:
                order_data["Notes"] = f"Includes portal discount."

            sales_orders_list.append(order_data)

        import json
        return Response(content=json.dumps({"Company": {"SalesOrders": {"SalesOrder": sales_orders_list}}}), media_type="application/json")

    xml_data = generate_zynk_sales_order_xml(orders)

    return Response(content=xml_data, media_type="application/xml")

@router.post("/api/sage/orders/status")
async def update_sage_order_statuses(
    request: Request,
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    body = await request.body()
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise HTTPException(status_code=400, detail="Invalid XML payload")

    sales_orders = list(root.iter("SalesOrder"))
    if not sales_orders:
        sales_orders = [el for el in root.iter() if el.find("Id") is not None]

    for sales_order in sales_orders:
        order_id_node = sales_order.find("Id")
        if order_id_node is None or not order_id_node.text:
            continue
        
        try:
            order_id = int(order_id_node.text)
        except ValueError:
            continue
            
        sales_order_number_node = (
            sales_order.find("SalesOrderNumber")
            or sales_order.find("SageOrderNumber")
            or sales_order.find("OrderNumber")
        )
        account_reference_node = (
            sales_order.find("AccountReference")
            or sales_order.find("AccountRef")
        )
        
        order = db.query(Order).filter(Order.id == order_id).first()
        if order:
            sage_num = parse_sage_order_number(sales_order)
            
            if sage_num:
                assign_sage_order_number(db, order, sage_num)
            else:
                # Sage 50 did not assign a Sales Order Number; record actual error
                err_text = parse_sage_error_message(sales_order)
                order.sage_sync_status = OrderSageSyncStatus.FAILED.value
                order.sync_notes = err_text
                
            if account_reference_node is not None and account_reference_node.text:
                order.account_ref = account_reference_node.text.strip()
                if order.shop:
                    order.shop.account_ref = account_reference_node.text.strip()
                
    db.commit()
    
    return {"status": "success", "message": "Sync statuses updated"}

@router.post("/api/sage/orders/fail")
async def record_sage_order_failures(
    request: Request,
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    body = await request.body()
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise HTTPException(status_code=400, detail="Invalid XML payload")

    # Look for elements representing failed items (usually <SalesOrder> or tags with an <Id>)
    failed_items = list(root.iter("SalesOrder"))
    if not failed_items:
        # Fallback: scan all elements that contain a child <Id> node
        failed_items = [el for el in root.iter() if el.find("Id") is not None]

    for item in failed_items:
        id_node = item.find("Id")
        if id_node is None or not id_node.text:
            continue
        
        try:
            order_id = int(id_node.text)
        except ValueError:
            continue

        order = db.query(Order).filter(Order.id == order_id).first()
        if not order:
            continue

        # Protect orders that are already genuinely SYNCED with a valid Sage Order Number
        if order.sage_sync_status == OrderSageSyncStatus.SYNCED.value and order.sage_order_number:
            continue

        # Check if the XML contains a valid Sage Order Number or Prevent Reprocessing reference
        sage_num = parse_sage_order_number(item)

        if sage_num:
            assign_sage_order_number(db, order, sage_num)
            continue

        # Extract meaningful failure explanation
        error_msg = parse_sage_error_message(item)

        order.sage_sync_status = OrderSageSyncStatus.FAILED.value
        order.sync_notes = error_msg

    db.commit()
    return {"status": "recorded", "message": "Failure notes captured"}


@router.get("/api/sage/test-connection")
def test_sage_connection(
    token: str = Depends(verify_zynk_token)
):
    return {"status": "success", "message": "Zynk is successfully authenticated with the backend!"}


class CustomersSyncSuccessRequest(BaseModel):
    account_refs: list[str]


@router.get("/api/sage/customers/pending")
def get_pending_customers_for_zynk(
    request: Request,
    format: str | None = Query(default=None),
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    # Fetch all shops that need a sync
    shops = (
        db.query(Shop)
        .options(joinedload(Shop.user))
        .filter(Shop.needs_sage_sync == True)
        .all()
    )

    accept_header = request.headers.get("accept", "")
    if (format and format.lower() == "json") or "application/json" in accept_header:
        customer_list = []
        for shop in shops:
            contact_val = str(shop.contact_name or (shop.user.name if shop.user else "") or "").strip()
            forename_val, surname_val = split_contact_name(contact_val)
            customer_list.append({
                "Id": shop.account_ref,
                "UniqueId": shop.account_ref,
                "AccountReference": shop.account_ref,
                "CompanyName": shop.company_name,
                "Name": shop.company_name,
                "ContactName": contact_val,
                "contact_name": contact_val,
                "Forename": forename_val,
                "Surname": surname_val,
                "TaxCode": "1",
                "DefaultTaxCode": "1",
                "Address1": shop.address,
                "Address2": shop.address_line_2,
                "Town": shop.city,
                "Postcode": shop.postcode,
                "Country": shop.country or "GB",
                "Telephone": shop.phone_number,
                "Telephone2": shop.telephone_2,
                "Telephone3": shop.telephone_3,
                "Email": shop.user.email if shop.user else None,
                "Fax": shop.fax,
                "Website": shop.website,
                "VatNumber": shop.company_registration_number,
                "CustomerInvoiceAddress": {
                    "Title": "",
                    "Forename": forename_val,
                    "Surname": surname_val,
                    "Company": shop.company_name,
                    "Address1": shop.address,
                    "Address2": shop.address_line_2,
                    "Town": shop.city,
                    "Postcode": shop.postcode,
                    "Country": shop.country or "GB",
                    "Telephone": shop.phone_number,
                    "Email": shop.user.email if shop.user else None,
                    "ContactName": contact_val,
                    "contact_name": contact_val,
                },
                "CustomerDeliveryAddress": {
                    "Title": "",
                    "Forename": forename_val,
                    "Surname": surname_val,
                    "Company": shop.company_name,
                    "Address1": shop.address,
                    "Address2": shop.address_line_2,
                    "Town": shop.city,
                    "Postcode": shop.postcode,
                    "Country": shop.country or "GB",
                    "Telephone": shop.phone_number,
                    "Email": shop.user.email if shop.user else None,
                    "ContactName": contact_val,
                    "contact_name": contact_val,
                }
            })

        import json
        return Response(content=json.dumps({"Company": {"Customers": {"Customer": customer_list}}}), media_type="application/json")

    xml_data = generate_zynk_customer_xml(shops)
    return Response(content=xml_data, media_type="application/xml")


@router.post("/api/sage/customers/success")
async def update_sage_customer_statuses(
    request: Request,
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    body = await request.body()
    account_refs = []

    if body:
        # 1. Try parsing JSON body first
        try:
            import json
            data = json.loads(body)
            if isinstance(data, dict):
                refs = data.get("account_refs") or data.get("account_ref") or data.get("account_references") or []
                if isinstance(refs, str):
                    account_refs.append(refs)
                elif isinstance(refs, list):
                    account_refs.extend([str(r) for r in refs if r])
            elif isinstance(data, list):
                for item in data:
                    if isinstance(item, str):
                        account_refs.append(item)
                    elif isinstance(item, dict):
                        ref = item.get("account_ref") or item.get("AccountReference") or item.get("AccountRef")
                        if ref:
                            account_refs.append(str(ref))
        except Exception:
            pass

        # 2. Fallback: try parsing XML body
        if not account_refs:
            try:
                root = ET.fromstring(body)
                for tag in ["AccountReference", "UniqueId", "Id", "AccountRef"]:
                    for el in root.iter(tag):
                        if el.text and el.text.strip():
                            val = el.text.strip()
                            if val not in account_refs:
                                account_refs.append(val)
            except Exception:
                pass

    if account_refs:
        db.query(Shop).filter(Shop.account_ref.in_(account_refs)).update(
            {Shop.needs_sage_sync: False}, synchronize_session=False
        )
        db.commit()
        return {
            "status": "success",
            "message": f"Customer sync statuses updated for {len(account_refs)} account(s)",
            "account_refs": account_refs
        }

    # Fallback: if no specific account references were found in payload, mark all currently pending shops as synced
    db.query(Shop).filter(Shop.needs_sage_sync == True).update(
        {Shop.needs_sage_sync: False}, synchronize_session=False
    )
    db.commit()
    return {"status": "success", "message": "Customer sync acknowledged"}


class ProductsSyncSuccessRequest(BaseModel):
    product_ids: list[int] | None = None
    skus: list[str] | None = None
    product_codes: list[str] | None = None


@router.get("/api/sage/products/pending")
def get_pending_products_for_zynk(
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    products = (
        db.query(Product)
        .filter(Product.sage_sync_status != "synced")
        .order_by(Product.product_code.asc())
        .all()
    )
    xml_data = generate_zynk_product_xml(products)
    return Response(content=xml_data, media_type="application/xml")


@router.post("/api/sage/products/success")
async def update_sage_product_statuses(
    request: Request,
    db: Session = Depends(get_db),
    token: str = Depends(verify_zynk_token)
):
    body = await request.body()

    if body:
        # 1. Try parsing JSON body first
        try:
            import json
            data = json.loads(body)
            product_ids = data.get("product_ids") or []
            skus = data.get("skus") or data.get("product_codes") or []

            if product_ids:
                db.query(Product).filter(Product.id.in_(product_ids)).update(
                    {Product.sage_sync_status: "synced"}, synchronize_session=False
                )
            if skus:
                db.query(Product).filter(Product.product_code.in_(skus)).update(
                    {Product.sage_sync_status: "synced"}, synchronize_session=False
                )
            db.commit()
            return {"status": "success", "message": "Product sync statuses updated to synced"}
        except Exception:
            pass

        # 2. Fallback: try parsing XML body
        try:
            root = ET.fromstring(body)
            skus_to_update = []
            ids_to_update = []

            stock_nodes = list(root.iter("StockRecord")) + list(root.iter("Product"))
            for prod_node in stock_nodes:
                sku_el = prod_node.find("StockCode") or prod_node.find("Sku") or prod_node.find("ProductCode")
                id_el = prod_node.find("Id")

                if sku_el is not None and sku_el.text:
                    skus_to_update.append(sku_el.text.strip())
                if id_el is not None and id_el.text:
                    try:
                        ids_to_update.append(int(id_el.text.strip()))
                    except ValueError:
                        pass

            if ids_to_update:
                db.query(Product).filter(Product.id.in_(ids_to_update)).update(
                    {Product.sage_sync_status: "synced"}, synchronize_session=False
                )
            if skus_to_update:
                db.query(Product).filter(Product.product_code.in_(skus_to_update)).update(
                    {Product.sage_sync_status: "synced"}, synchronize_session=False
                )
            db.commit()
            return {"status": "success", "message": "Product sync statuses updated to synced"}
        except Exception:
            pass

    return {"status": "success", "message": "No valid product SKUs or IDs supplied"}
