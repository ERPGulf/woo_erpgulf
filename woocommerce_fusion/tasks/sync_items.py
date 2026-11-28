import html
import json
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple
import re  

import frappe
from erpnext.stock.doctype.item.item import Item
from frappe import ValidationError, _, _dict
from frappe.query_builder import Criterion
from frappe.utils import get_datetime, now
from jsonpath_ng.ext import parse

from woocommerce_fusion.exceptions import SyncDisabledError
from woocommerce_fusion.tasks.sync import SynchroniseWooCommerce
from woocommerce_fusion.woocommerce.doctype.woocommerce_product.woocommerce_product import (
    WooCommerceProduct,
)
from woocommerce_fusion.woocommerce.doctype.woocommerce_server.woocommerce_server import (
    WooCommerceServer,
)
from woocommerce_fusion.woocommerce.woocommerce_api import (
    generate_woocommerce_record_name_from_domain_and_id,
)
from woocommerce import API
from frappe.utils import nowdate



def run_item_sync_from_hook(doc, method):
    """
    Intended to be triggered by a Document Controller hook from Item
    """
    if (
        doc.doctype == "Item"
        and not doc.flags.get("created_by_sync", None)
        and len(doc.woocommerce_servers) > 0
    ):
        frappe.msgprint(
            _("Background sync to WooCommerce triggered for {0} {1}").format(frappe.bold(doc.name), method),
            indicator="blue",
            alert=True,
        )
        frappe.enqueue(clear_sync_hash_and_run_item_sync, item_code=doc.name)


def clear_woo_link_on_new_item(doc, method=None):
    """
    Item before_insert hook. A new Item made with ERPNext "Duplicate" copies the
    original's WooCommerce rows, Woo ID included, so its syncs would overwrite the
    original's product. A new Item starts unlinked; the first sync creates its own
    product. Items created BY the sync (from a Woo product) keep their ID.
    """
    if doc.flags.get("created_by_sync"):
        return
    for row in doc.get("woocommerce_servers") or []:
        row.woocommerce_id = None
        row.woocommerce_last_sync_hash = None


def trash_woo_product_on_item_delete(doc, method=None):
    """
    Item on_trash hook. Deleting an Item in ERPNext never touched WooCommerce, so its
    product stayed live and kept the SKU; a re-imported Item then got a second product
    without a SKU (16 Nov 2026: 376 kits). Move the linked product (and its WPML
    translations) to the Woo trash: frees the SKU, reversible from Woo > Products > Trash.
    Runs only after the delete commits, so a rolled-back delete trashes nothing.
    """
    targets = [
        (row.woocommerce_server, row.woocommerce_id)
        for row in (doc.get("woocommerce_servers") or [])
        if row.woocommerce_server and row.woocommerce_id
    ]
    if targets:
        frappe.enqueue(
            "woocommerce_fusion.tasks.sync_items.trash_woo_products",
            targets=targets,
            item_code=doc.name,
            enqueue_after_commit=True,
        )


def trash_woo_products(targets, item_code=None):
    for server_name, product_id in targets:
        try:
            server = frappe.db.get_value(
                "WooCommerce Server",
                server_name,
                ["woocommerce_server_url", "api_consumer_key", "api_consumer_secret", "enable_sync"],
                as_dict=True,
            )
            if not server or not server.enable_sync:
                continue
            wcapi = API(
                url=(server.woocommerce_server_url or "").rstrip("/"),
                consumer_key=server.api_consumer_key,
                consumer_secret=server.api_consumer_secret,
                version="wc/v3",
                timeout=40,
            )
            ids = [int(product_id)]
            # WPML: the English twin carries the same SKU, trash it too
            res = wcapi.get(f"products/{product_id}", params={"_fields": "id,translations"})
            if res.status_code == 200:
                for tid in ((res.json() or {}).get("translations") or {}).values():
                    if tid and int(tid) not in ids:
                        ids.append(int(tid))
            for pid in ids:
                r = wcapi.delete(f"products/{pid}")  # no force=true -> Woo trash
                if r.status_code not in (200, 404, 410):
                    frappe.log_error(
                        "Woo trash on Item delete failed",
                        f"Item {item_code}: product {pid} HTTP {r.status_code} {r.text[:300]}",
                    )
        except Exception:
            frappe.log_error("Woo trash on Item delete failed", frappe.get_traceback())


@frappe.whitelist()
def run_item_sync(
    item_code: Optional[str] = None,
    item: Optional[Item] = None,
    woocommerce_product_name: Optional[str] = None,
    woocommerce_product: Optional[WooCommerceProduct] = None,
    enqueue=False,
) -> Tuple[Item, WooCommerceProduct]:
    """
    Helper funtion that prepares arguments for item sync
    """
    # Validate inputs, at least one of the parameters should be provided
    # frappe.log_error(
    #     title="run_item_sync Debug",
    #     message=frappe.as_json({
    #         "item_code": item_code,
    #         "item": item.as_dict() if item else None,
    #         "woocommerce_product_name": woocommerce_product_name,
    #         "woocommerce_product": woocommerce_product.as_dict() if woocommerce_product else None,
    #         "enqueue": enqueue,
    #     })
    # )
 
    if not any([item_code, item, woocommerce_product_name, woocommerce_product]):
        raise ValueError(
            (
                "At least one of item_code, item, woocommerce_product_name, woocommerce_product parameters required"
            )
        )

    # Get ERPNext Item and WooCommerce product if they exist
    if woocommerce_product or woocommerce_product_name:
        # frappe.log_error("64")
        if not woocommerce_product:
            # frappe.log_error("66")
            woocommerce_product = frappe.get_doc(
                {"doctype": "WooCommerce Product", "name": woocommerce_product_name}
            )
            woocommerce_product.load_from_db()

        # Trigger sync
        # frappe.log_error("73")
        sync = SynchroniseItem(woocommerce_product=woocommerce_product)
        if enqueue:
            frappe.enqueue(sync.run)
        else:
            sync.run()

    elif item or item_code:
        # frappe.log_error("92")
        if not item:
            item = frappe.get_doc("Item", item_code)
            
        # 🧠 --- VALIDATION BEFORE SYNC ---
        # Check price
        price_doc = frappe.get_all(
            "Item Price",
            filters={"item_code": item.item_code, "price_list": "Standard Selling"},
            fields=["price_list_rate"],
            limit=1
        )
        price = price_doc[0].price_list_rate if price_doc else 0.0

        if item.custom_disable_sync == 1:
            frappe.log_error("❌ Skipped Item Sync", f"Item {item.item_code} not synced — 'Disable sync' is ticked")
            return (None, None)

        # "Disable sync if not in stock": skip only when there is no sellable stock
        # (kits: worked out from their parts) AND the item is not on the website yet.
        # Items already on the website still sync, so the website shows them out of stock.
        if item.custom_disable_sync_if_not_in_stock == 1:
            on_website = any(str(s.woocommerce_id or "").strip() not in ("", "0") for s in (item.woocommerce_servers or []))
            if not on_website and get_erp_stock_total(item.item_code) <= 0:
                frappe.log_error("❌ Skipped Item Sync", f"Item {item.item_code} not synced — no stock and 'Disable sync if not in stock' is ticked")
                return (None, None)
                   
        if not price or price <= 0:
            frappe.log_error(
                "❌ Skipped Item Sync",
                f"Item {item.item_code} not synced — Price: {price}"
            )
            return (None, None)
        
        if not item.woocommerce_servers:
            
            frappe.get_doc({
                "doctype": "Woo Sync Log",
                "item_code": item.item_code,
                "item_name": item.item_name,
                "sync_date": frappe.utils.nowdate(),
                "sync_time": frappe.utils.nowtime(),
                "status": "Skipped",
                "skip_reason": "No WooCommerce Server defined for this item",
                "sync_trigger": "Bulk",
            }).insert(ignore_permissions=True)
            frappe.db.commit()
            return (None, None)
        for wc_server in item.woocommerce_servers:
            try:
                sync = SynchroniseItem(
                    item=ERPNextItemToSync(item=item, item_woocommerce_server_idx=wc_server.idx)
                )
                if enqueue:
                    frappe.enqueue(sync.run)
                else:
                    sync.run()
            except IndexError:
                frappe.log_error(f"WooCommerce server index out of range for item {item.item_code}", "Sync Skip")
                continue

    return (
        sync.item.item if sync and sync.item else None,
        sync.woocommerce_product if sync else None,
    )


def sync_woocommerce_products_modified_since(date_time_from=None):
    """
    Get list of WooCommerce products modified since date_time_from
    """
    wc_settings = frappe.get_doc("WooCommerce Integration Settings")

    if not date_time_from:
        date_time_from = wc_settings.wc_last_sync_date_items

    # Validate
    if not date_time_from:
        error_text = _(
            "'Last Items Syncronisation Date' field on 'WooCommerce Integration Settings' is missing"
        )
        frappe.log_error(
            "WooCommerce Items Sync Task Error",
            error_text,
        )
        raise ValueError(error_text)

    wc_products = get_list_of_wc_products(date_time_from=date_time_from)
    for wc_product in wc_products:
        try:
            run_item_sync(woocommerce_product=wc_product, enqueue=True)
        # Skip items with errors, as these exceptions will be logged
        except Exception:
            pass

    frappe.db.set_single_value("WooCommerce Settings", "wc_last_sync_date_items", now())


@dataclass
class ERPNextItemToSync:
    """Class for keeping track of an ERPNext Item and the relevant WooCommerce Server to sync to"""

    item: Item
    item_woocommerce_server_idx: int

    @property
    def item_woocommerce_server(self):
        # Match the child row by its idx VALUE (robust against un-normalised idx
        # from imports), falling back to positional lookup.
        for s in self.item.woocommerce_servers:
            if s.idx == self.item_woocommerce_server_idx:
                return s
        return self.item.woocommerce_servers[self.item_woocommerce_server_idx - 1]
        

class SynchroniseItem(SynchroniseWooCommerce):
    """
    Class for managing synchronisation of WooCommerce Product with ERPNext Item
    """

    def __init__(
        self,
        servers: list = None,
        item: Optional[ERPNextItemToSync] = None,
        woocommerce_product: Optional[WooCommerceProduct] = None,
    ) -> None:
        super().__init__(servers)
        self.item = item
        self.woocommerce_product = woocommerce_product
        self.settings = frappe.get_cached_doc("WooCommerce Integration Settings")
        if not servers:
            servers = frappe.get_all(
                "WooCommerce Server",
                fields=["name","woocommerce_server_url", "api_consumer_key", "api_consumer_secret", "enable_sync"],
                filters={"enable_sync": 1},
                limit=1
            )
        if servers and len(servers) > 0:
            server = servers[0] if isinstance(servers[0], dict) else servers[0].as_dict()             
            self.server_name = server.get("name")
            self.server_doc = frappe.get_cached_doc("WooCommerce Server", self.server_name)
            self.wcapi = API(url=server.get("woocommerce_server_url").rstrip('/'),consumer_key=server.get("api_consumer_key"),consumer_secret=server.get("api_consumer_secret"),version="wc/v3")
            self.consumer_key = server.get("api_consumer_key")
            self.consumer_secret = server.get("api_consumer_secret")
        else:
            self.wcapi = None

    def run(self):
        """
        Run synchronisation
        """
        try:
            self.get_corresponding_item_or_product()
            self.sync_wc_product_with_erpnext_item()
        except Exception as err:
            try:
                woocommerce_product_dict = (
                    self.woocommerce_product.as_dict()
                    if isinstance(self.woocommerce_product, WooCommerceProduct)
                    else self.woocommerce_product
                )
            except ValidationError as e:
                woocommerce_product_dict = self.woocommerce_product
            error_message = f"{frappe.get_traceback()}\n\nItem Data: \n{str(self.item) if self.item else ''}\n\nWC Product Data \n{str(woocommerce_product_dict) if self.woocommerce_product else ''})"
            raise err

    def get_corresponding_item_or_product(self):
        """
        If we have an ERPNext Item, get the corresponding WooCommerce Product
        If we have a WooCommerce Product, get the corresponding ERPNext Item
        """
        if (
            self.item and not self.woocommerce_product and self.item.item_woocommerce_server.woocommerce_id
        ):
            # Validate that this Item's WooCommerce Server has sync enabled
            wc_server = frappe.get_cached_doc(
                "WooCommerce Server", self.item.item_woocommerce_server.woocommerce_server
            )
            if not wc_server.enable_sync:
                raise SyncDisabledError(wc_server)

            wc_products = get_list_of_wc_products(item=self.item)
            if len(wc_products) == 0:
                # raise ValueError(
                # 	f"No WooCommerce Product found with ID {self.item.item_woocommerce_server.woocommerce_id} on {self.item.item_woocommerce_server.woocommerce_server}"
                # )
                frappe.log_error(
                    title="WooCommerce Product Not Found",
                    message=f"No WooCommerce Product found for ID {self.item.item_woocommerce_server.woocommerce_id} on {self.item.item_woocommerce_server.woocommerce_server}. Recreating..."
                )
                self.create_woocommerce_product(self.item)
            else:
                self.woocommerce_product = wc_products[0]
                self.check_woo_link()

        if self.woocommerce_product and not self.item:
            self.get_erpnext_item()

    def check_woo_link(self):
        """
        The stored Woo ID must point at THIS item's own product (Woo SKU == item code).
        An item made with ERPNext "Duplicate" keeps the original item's Woo ID, and every
        sync would then overwrite the other item's product. When the SKU differs:
          - link to the product that already carries this item's SKU, if there is one
          - otherwise forget the wrong ID, so the sync creates this item's own product
        """
        code = (self.item.item.item_code or "").strip()
        wc_sku = (getattr(self.woocommerce_product, "sku", "") or "").strip()
        if not wc_sku or wc_sku == code:
            return

        iws = self.item.item_woocommerce_server
        wrong_id = iws.woocommerce_id
        if not self.wcapi:
            # Can't look the SKU up -> stop here rather than overwrite someone else's product
            frappe.throw(_("Woo ID {0} of {1} belongs to SKU {2}; WooCommerce API not available").format(
                wrong_id, code, wc_sku))

        res = self.wcapi.get("products", params={"sku": code, "per_page": 10, "_fields": "id,sku,lang"}).json()
        hits = [p for p in (res if isinstance(res, list) else []) if (p.get("sku") or "").strip() == code]
        right_id = ""
        if hits:
            arabic = [p for p in hits if p.get("lang") == "ar"]
            right_id = str(sorted(arabic or hits, key=lambda p: int(p["id"]))[0]["id"])

        frappe.db.set_value(
            "Item WooCommerce Server",
            iws.name,
            {"woocommerce_id": right_id, "woocommerce_last_sync_hash": None},
            update_modified=False,
        )
        iws.woocommerce_id = right_id
        frappe.log_error(
            "Woo ID corrected",
            "{0}: stored Woo ID {1} belongs to SKU {2}. {3}".format(
                code, wrong_id, wc_sku,
                "Linked to product {0}.".format(right_id) if right_id
                else "Cleared; a new product will be created for this item."),
        )
        if right_id:
            found = get_list_of_wc_products(item=self.item)
            self.woocommerce_product = found[0] if found else None
        else:
            self.woocommerce_product = None

    def get_erpnext_item(self):
        """
        Get erpnext item for a WooCommerce Product
        """
        if not all(
            [self.woocommerce_product.woocommerce_server, self.woocommerce_product.woocommerce_id]
        ):
            raise ValueError("Both woocommerce_server and woocommerce_id required")

        iws = frappe.qb.DocType("Item WooCommerce Server")
        itm = frappe.qb.DocType("Item")

        and_conditions = [
            iws.woocommerce_server == self.woocommerce_product.woocommerce_server,
            iws.woocommerce_id == self.woocommerce_product.woocommerce_id,
        ]

        item_codes = (
            frappe.qb.from_(iws)
            .join(itm)
            .on(iws.parent == itm.name)
            .where(Criterion.all(and_conditions))
            .select(iws.parent, iws.name)
            .limit(1)
        ).run(as_dict=True)

        found_item = frappe.get_doc("Item", item_codes[0].parent) if item_codes else None
        if found_item:
            self.item = ERPNextItemToSync(
                item=found_item,
                item_woocommerce_server_idx=next(
                    server.idx for server in found_item.woocommerce_servers if server.name == item_codes[0].name
                ),
            )

    def sync_wc_product_with_erpnext_item(self):
        """
        Syncronise Item between ERPNext and WooCommerce
        """
        # frappe.log_error("255")
        if self.item and not self.woocommerce_product:
            # frappe.log_error("no woo product" )
            # create missing product in WooCommerce
            self.create_woocommerce_product(self.item)
            # self.update_woocommerce_product(self.woocommerce_product, self.item)
        elif self.woocommerce_product and not self.item:
            # create missing item in ERPNext
            self.create_item(self.woocommerce_product)
        elif self.item and self.woocommerce_product:
            # both exist, check sync hash
            # frappe.log_error("264")
            self.update_woocommerce_product(self.woocommerce_product, self.item)

            # if (
            #     10==10
            #     # self.woocommerce_product.woocommerce_date_modified
            #     # != self.item.item_woocommerce_server.woocommerce_last_sync_hash
            # ):
            #     # frappe.log_error("269")
            #     # if get_datetime(self.woocommerce_product.woocommerce_date_modified) > get_datetime(
            #     # 	self.item.item.modified
            #     # ):
            #     # 	frappe.log_error("273")
            #     # 	self.update_item(self.woocommerce_product, self.item)
            #     if get_datetime(self.woocommerce_product.woocommerce_date_modified) < get_datetime(
            #         self.item.item.modified
            #     ):
            #         frappe.log_error("276")
            #         self.update_woocommerce_product(self.woocommerce_product, self.item)

    def update_item(self, woocommerce_product: WooCommerceProduct, item: ERPNextItemToSync):
        """
        Update the ERPNext Item with fields from it's corresponding WooCommerce Product
        """
        # frappe.log_error("new")
        return # Added this line bcs Woo to ERP not requred. only one side
        item_dirty = False
        if item.item.item_name != woocommerce_product.woocommerce_name:
            item.item.item_name = woocommerce_product.woocommerce_name
            item_dirty = True

        fields_updated, item.item = self.set_item_fields(item=item.item)

        wc_server = frappe.get_cached_doc("WooCommerce Server", woocommerce_product.woocommerce_server)
        if wc_server.enable_image_sync:
            wc_product_images = json.loads(woocommerce_product.images)
            if len(wc_product_images) > 0:
                if item.item.image != wc_product_images[0]["src"]:
                    item.item.image = wc_product_images[0]["src"]
                    item_dirty = True

        if item_dirty or fields_updated:
            item.item.flags.created_by_sync = True
            item.item.save()

        self.set_sync_hash()

    def push_wc_product(self, product_id: int, meta=None, **fields) -> dict:
        import requests
        # WC_API_URL = "https://demo.mrkbatx.com/wp-json/wc/v3/products"        
        servers = frappe.get_all(
            "WooCommerce Server",
            fields=["woocommerce_server_url", "api_consumer_key", "api_consumer_secret", "enable_sync"],
            filters={"enable_sync": 1},
            limit=1
        )
        if servers and len(servers) > 0:
            server = servers[0] if isinstance(servers[0], dict) else servers[0].as_dict()       
            WC_CONSUMER_KEY = server.get("api_consumer_key")
            WC_CONSUMER_SECRET = server.get("api_consumer_secret")
            wc_base_url = server.get("woocommerce_server_url", "").rstrip("/")
            WC_API_URL = f"{wc_base_url}/wp-json/wc/v3/products"
            
        
        url = f"{WC_API_URL}/{product_id}"
        payload = {}

        for k, v in fields.items():
            if v is not None:
                payload[k] = v

        if meta is not None:
            if isinstance(meta, dict):
                payload["meta_data"] = [{"key": k, "value": str(v)} for k, v in meta.items()]
            elif isinstance(meta, list):
                payload["meta_data"] = meta
            else:
                frappe.log_error(f"push_wc_product: unsupported meta type {type(meta)}")

        if not payload:
            frappe.log_error("push_wc_product called with no fields or meta")
            # frappe.log_error("2")
            return {}

        try:
            resp = requests.put(
                url,
                auth=(WC_CONSUMER_KEY, WC_CONSUMER_SECRET),
                json=payload,
                timeout=(15, 120),
                stream=True,
            )
            status = resp.status_code
            resp.close()
            if status not in (200, 201):
                frappe.log_error("Woo API error", f"HTTP {status} for product {product_id}")
                return {"ok": False, "status": status, "product_id": product_id}
            return {"ok": True, "status": status, "product_id": product_id}
        except Exception as e:
            frappe.log_error(f"Woo API exception: {e}")
            return {"ok": False, "status": "exception", "error": str(e), "product_id": product_id}

    def _tracked_push(self, product_id, field_label, meta=None, **fields):
        try:
            result = self.push_wc_product(product_id, meta=meta, **fields)
            if not result:
                result = {"ok": False, "status": "empty", "product_id": product_id}
        except Exception as e:
            result = {"ok": False, "status": "exception", "error": str(e), "product_id": product_id}
        result["field"] = field_label
        if not hasattr(self, "_push_log"):
            self._push_log = []
        self._push_log.append(result)
        return result

    def log_sync_result(self, item_code, product_id, push_log, trigger="Manual", duration=0, traceback=""):
        try:
            from frappe.utils import nowdate, nowtime

            failed = [r for r in push_log if not r.get("ok")]
            success = [r for r in push_log if r.get("ok")]

            if not push_log:
                overall = "Failed"
            elif not failed:
                overall = "Success"
            elif not success:
                overall = "Failed"
            else:
                overall = "Partial"

            item = frappe.get_doc("Item", item_code)

            price_doc = frappe.get_all(
                "Item Price",
                filters={"item_code": item_code, "price_list": "Standard Selling"},
                fields=["price_list_rate"], limit=1
            )
            price = price_doc[0].price_list_rate if price_doc else 0.0

            bins = frappe.get_all("Bin", filters={"item_code": item_code}, fields=["actual_qty"])
            total_stock = sum(b.actual_qty for b in bins)

            is_bundle = bool(frappe.db.exists("Product Bundle", {"new_item_code": item_code}))
            compat_data, compat_count = self.build_compatibility_data(item_code)

            summary_lines = []
            for r in push_log:
                icon = "✅" if r.get("ok") else "❌"
                summary_lines.append(f"{icon} {r['field']}: HTTP {r.get('status', '?')}")

            frappe.get_doc({
                "doctype": "Woo Sync Log",
                "item_code": item_code,
                "item_name": item.item_name,
                "batch_id": frappe.cache().get_value(f"wc_batch_{item_code}") or "",
                "woo_name_arabic": item.custom_woo_name__arabic or "",
                "woocommerce_id": str(product_id),
                "woocommerce_server": self.server_name or "",
                "sync_date": nowdate(),
                "sync_time": nowtime(),
                "duration_seconds": round(duration, 2),
                "sync_trigger": trigger,
                "status": overall,
                "price_at_sync": price,
                "stock_at_sync": total_stock,
                "is_bundle": is_bundle,
                "has_images": 1 if item.custom_woo_image_url else 0,
                "has_compatibility": 1 if compat_count > 0 else 0,
                "total_api_calls": len(push_log),
                "successful_pushes": len(success),
                "failed_pushes": len(failed),
                "response_summary": "\n".join(summary_lines),
                "failed_fields": ", ".join([r["field"] for r in failed]) if failed else "",
                "error_detail": "\n".join([
                    f"{r['field']}: HTTP {r.get('status')} — {r.get('error', '')}"
                    for r in failed
                ]) if failed else "",
                "traceback": traceback,
            }).insert(ignore_permissions=True)
            frappe.db.commit()
        except Exception as e:
            frappe.log_error(f"Woo Sync Log write failed: {e}")

    def create_bundle_product(self, item, product_id=None):

        import requests
        import json

        try:
            bundle_name = frappe.db.get_value("Product Bundle", {"new_item_code": item.item.item_code}, "name")
            if not bundle_name:
                frappe.log_error("No Product Bundle found for item", item.item.item_code)
                return {}
            bundle_doc = frappe.get_doc("Product Bundle", bundle_name)

            # Ensure all child items exist in WooCommerce first
            self.ensure_children_synced(bundle_doc)

            bundle_items = []
            for row in bundle_doc.items:
                bundle_items.append({
                    "item_code": row.item_code,
                    "qty": row.qty,
                    "description": row.description or ""
                })

            if not bundle_items:
                frappe.log_error("No Product Bundle Items found", item.item.item_code)
                return {}
            woosb_ids = {}
            for idx, bi in enumerate(bundle_items):
                wc_id = frappe.db.get_value(
                    "Item WooCommerce Server",
                    {"parent": bi["item_code"]},
                    "woocommerce_id"
                )
                if wc_id:
                    key = f"k{idx}"
                    woosb_ids[key] = {
                        "id": str(wc_id),
                        "sku": bi["item_code"],
                        "qty": str(int(bi["qty"] or 1)),
                        "min": "",
                        "max": ""
                    }

            if not woosb_ids:
                frappe.log_error("No WooCommerce IDs found for bundle items", item.item.item_code)
                return {}
            
            	
            raw_name = item.item.item_name
            clean_name = self.get_woo_name(item.item)
            if not clean_name:
                clean_name = self.clean_product_name(raw_name)
            # raw_name = item.item.item_name
            # clean_name = self.clean_product_name(raw_name)
            # frappe.log_error("clean_name",clean_name )
            
            wc_product = frappe.get_doc({
                "doctype": "WooCommerce Product",
                "type": "woosb",
                "woocommerce_name": (clean_name or "")[:140],
                "woocommerce_server": item.item_woocommerce_server.woocommerce_server,
                # "woocommerce_id": wc_product_id,
                "regular_price": item.item.standard_rate or 0,
                "status": "publish",
                # "sku": item.item.item_code,
                "meta_data": json.dumps([
                    {"key": "adv_badge", "value": "combo"},
                    {"key": "woosb_ids", "value": woosb_ids}
                ])
            })
            wc_product.flags.ignore_sync = True
            wc_product.insert(ignore_permissions=True)
            self.woocommerce_product = wc_product
            wc_product.id=wc_product.woocommerce_id
            item.item_woocommerce_server.woocommerce_id = wc_product.woocommerce_id
            # Store the Woo ID on the link row only (same as simple products). Saving the
            # whole Item can fail on an unrelated field and lose the ID -> duplicate kits.
            frappe.db.set_value(
                "Item WooCommerce Server",
                item.item_woocommerce_server.name,
                "woocommerce_id",
                wc_product.woocommerce_id,
                update_modified=False,
            )
            frappe.db.commit()
            try:
                self.update_woocommerce_product(self.woocommerce_product, item)
            except Exception as e:
                frappe.log_error("Failed to update WooCommerce product after creation", str(e))
            # frappe.log_error(" Woo Bundle Synced Successfully")
        except Exception as e:
            frappe.log_error("🔥 Woo Bundle Creation Failed", frappe.get_traceback())
            return {}
        

    def clean_slug(self, text, max_length=140):
        import re
        import unidecode
        ascii_text = unidecode.unidecode(text)
        slug = re.sub(r'[^a-zA-Z0-9]+', '-', ascii_text).strip('-').lower()
        return slug[:max_length]
    
    # def strip_html(self,html_text: str) -> str:
    #     from bs4 import BeautifulSoup
    #     soup = BeautifulSoup(html_text, "html.parser")
    #     text = soup.get_text(separator="\n")
    #     return "\n".join(
    #         line.strip() for line in text.splitlines() if line.strip()
    #     )
        
    def strip_html(self, html_text: str) -> str:
        from bs4 import BeautifulSoup
        import re

        if not html_text:
            return ""
        text = html_text
        text = text.replace("\\n", "\n")
        text = re.sub(r'^\s*n\s*$', '', text, flags=re.MULTILINE)
        soup = BeautifulSoup(text, "html.parser")
        clean_text = soup.get_text(separator="\n")
        lines = [
            line.strip()
            for line in clean_text.splitlines()
            if line.strip()
        ]

        return "\n".join(lines)
            
        
    def update_woocommerce_product(
        self, wc_product: WooCommerceProduct, item: ERPNextItemToSync
    ) -> None:
        """
        Update the WooCommerce Product with fields from it's corresponding ERPNext Item
        """
        # Check the server this item is actually linked to. The previous version
        # took an arbitrary "limit=1" row with no enable_sync filter, so a single
        # disabled server (advmotors.sa) silently stopped every push site-wide.
        server = frappe.get_cached_doc(
            "WooCommerce Server", item.item_woocommerce_server.woocommerce_server
        )
        if not server.enable_sync:
            frappe.log_error(
                "Woo sync disabled for server",
                "Item {0}: server {1} has enable_sync = 0".format(
                    item.item.item_code, server.name
                ),
            )
            return

        import time
        self._push_log = []
        self._sync_start = time.time()

        # frappe.log_error("351")
        wc_product_dirty = False
        is_bundle = frappe.db.exists("Product Bundle", {"new_item_code": item.item.item_code})		
        raw_name = item.item.item_name
        clean_name = self.get_woo_name(item.item)
        if not clean_name:
            clean_name = self.clean_product_name(raw_name)
        # Excel imports leave "_x000D_" (an escaped line-break character) in the text; remove it
        clean_name = re.sub(r"_x000[dD]_", "", clean_name or "").strip()
        # Use the item's Arabic Woo name for ALL products (bundles included) so the
        # data-entry team maintains one field (custom_woo_name__arabic) everywhere.
        if wc_product.woocommerce_name != clean_name[:140]:
            wc_product.woocommerce_name = clean_name[:140]
            wc_product_dirty = True
                
        # short_slug = self.clean_slug(wc_product.woocommerce_name)
        # wc_product.slug = short_slug
        # wc_product_dirty = True
        # product_fields_changed, wc_product = self.set_product_fields(wc_product, item)
        # if product_fields_changed:
            # wc_product_dirty = True
            
        slug_source = wc_product.woocommerce_name or item.item.item_code
        short_slug = self.clean_slug(slug_source)
        # frappe.log_error("short_slug",short_slug)
        if not short_slug:
            short_slug = item.item.item_code.lower()
        short_slug = short_slug[:140]
        if wc_product.slug != short_slug:
            wc_product.slug = short_slug
            wc_product_dirty = True
            
            
        product_id = (
            getattr(wc_product, "woocommerce_id", None)
            or getattr(wc_product, "id", None)
            or wc_product.get("woocommerce_id")
            or wc_product.get("id")
            or wc_product.get("product_id")
        )

        # Push name and slug via API directly — no wc_product.save() needed
        name_to_push = (wc_product.woocommerce_name or clean_name or "")[:140]
        slug_to_push = (wc_product.slug or self.clean_slug(name_to_push))[:140]
        self._tracked_push(product_id, "name_slug", name=name_to_push, slug=slug_to_push)
        self._tracked_push(product_id, "sku", sku=item.item.item_code)
        # Kits must be WPC bundles. A kit first created as "simple" (Item synced before
        # its Product Bundle existed) was never converted, so it showed no parts.
        if is_bundle:
            self._tracked_push(product_id, "type", type="woosb")

        # frappe.log_error("item code",item.item.item_code)

        # push images
        image_urls = str(item.item.custom_woo_image_url or "").strip()
        if image_urls:
            image_list = [url.strip() for url in image_urls.split(",") if url.strip()]
            if image_list:
                main_image = {"src": image_list[0]}
                gallery_images = [{"src": url} for url in image_list[1:]]
                self._tracked_push(product_id, "images", images=[main_image] + gallery_images)
        
        # push description
        # description_text = self.build_item_description(item.item.item_code)
        description=item.item.custom_woo_description
        description_text=""
        if description:
            description_text = self.strip_html(description)
        short_description=item.item.custom_woo__short_description
        # Excel imports leave "_x000D_" (an escaped line-break character) in the text; remove it
        description_text = re.sub(r"_x000[dD]_", "", description_text or "")
        if short_description:
            short_description = re.sub(r"_x000[dD]_", "", short_description)
        self._tracked_push(product_id, "description", description=description_text, short_description=short_description)
        

        # Sync shipping class from ERPNext custom field
        shipping_class = item.item.custom_shipping_class or ""
        if shipping_class:
            try:
                self._tracked_push(product_id, "shipping_class", shipping_class=shipping_class)

                # frappe.log_error(
                #     "Shipping class synced",
                #     f"Item: {item.item.item_name}, Shipping Class: {shipping_class}"
                # )
            except Exception as e:
                frappe.log_error(
                    f"Failed to push shipping class for {item.item.item_name}: {e}"
                )
        
        # Push attributes
        wc_attributes = []
        for attr in item.item.custom_woo_attribuetes or []:
            options = []
            # translated_name = self.translate_text(attr.name1)
            translated_name = attr.name1
            if translated_name =="Compatible":
                raw_options = attr.values or ""
                if raw_options:
                    # translated_opt = self.translate_text(raw_options)
                    translated_opt = raw_options
                    options.append(translated_opt)
            else:
                raw_options = (attr.values or "").split(",")
                for opt in raw_options:
                    clean_opt = opt.strip()
                    if clean_opt:
                        # translated_opt = self.translate_text(clean_opt)
                        translated_opt = clean_opt
                        options.append(translated_opt)

            wc_attributes.append({
                "id": 0,
                "name": translated_name,          
                "visible": bool(attr.visible),
                "variation": False,
                "options": options                
            })
        if wc_attributes:
            self._tracked_push(product_id, "attributes", attributes=wc_attributes)


                # 🏷 Branch-wise stock — only mapped web branches, strict per-branch
        try:
            branch_qty = _branch_qty_map(item.item.item_code)
            meta_data = {}
            slugs = list(branch_qty.items())
            for index, (slug, qty) in enumerate(slugs):
                meta_data[f"branch_stock_{index}_branch"] = slug
                meta_data[f"branch_stock_{index}_stock_qty"] = int(qty)
            # clear stale rows from a previous larger sync (old data had up to 7)
            for index in range(len(slugs), 10):
                meta_data[f"branch_stock_{index}_branch"] = ""
                meta_data[f"branch_stock_{index}_stock_qty"] = "0"
            meta_data["branch_stock"] = len(slugs)
            self._tracked_push(product_id, "branch_stock", meta=meta_data)
        except Exception as e:
            frappe.log_error("Branch Stock Sync Failed", str(e))

        
        # For kits, tell WooSB to respect the bundle's own stock BEFORE pushing the
        # number. On read the plugin recomputes bundle stock from the children and
        # stamps _stock with that value unless woosb_manage_stock is already "on",
        # which is why a fresh kit otherwise needs two sync passes to settle.
        if is_bundle:
            self._tracked_push(product_id, "woosb_manage_stock_pre",
                               meta={"woosb_manage_stock": "on"})

        try:
                        # Headline = sum of mapped web branches (kits: strict per-branch)
            total_qty = get_erp_stock_total(item.item.item_code)
                

            if total_qty > 0:
                stock_status = "instock"
                backorders = "no"  
            else:
                stock_status = "onbackorder"  
                backorders = "notify"         
            self._tracked_push(product_id, "stock", manage_stock=True, stock_quantity=int(total_qty), stock_status=stock_status, backorders=backorders)

            # frappe.log_error(
            #     "Stock synced",
            #     f"Item: {item.item.item_code}, Qty: {total_qty}, "
            #     f"Status: {stock_status}, Backorders: {backorders}"
            # )

        except Exception as e:
            frappe.log_error("Stock sync failed", str(e))

        # 🏷 Sync Price 
        try:
            from frappe.utils import getdate
            from datetime import date
            price_doc = frappe.get_all(
                "Item Price",
                filters={
                    "item_code": item.item.item_code,
                    "price_list": "Standard Selling"
                },
                fields=["price_list_rate"],
                limit=1
            )

            original_price = price_doc[0].price_list_rate if price_doc else 0.0
            sale_price = original_price
            offer_name = frappe.db.get_value(
                "WooCommerce Server",
                self.server_doc.name,
                "custom_offer_list"
            )

            exclude_doc_name = frappe.db.get_value(
                "WooCommerce Server",
                self.server_doc.name,
                "custom_exclude_offer_list"
            )
            offer = frappe.get_doc("POS Offer", offer_name) if offer_name else None
            exclude_doc = frappe.get_doc("Exclude Offer", exclude_doc_name) if exclude_doc_name else None
            is_globally_excluded = False
            if exclude_doc:
                for row in exclude_doc.item_exclude_from_all_offer:
                    # frappe.log_error("Checking global exclusion", f"Row item: {row.item}, Item code: {item.item.item_code}")
                    if row.item == item.item.item_code:
                        is_globally_excluded = True
                        break
                if not is_globally_excluded:
                    for row in exclude_doc.item_group:
                        if row.item_group == item.item.item_group:
                            is_globally_excluded = True
                            break
                if not is_globally_excluded:
                    for row in exclude_doc.brand_exclude_from_all_offer:
                        if row.brand == item.item.brand:
                            is_globally_excluded = True
                            break
            if not is_globally_excluded and offer:
                today = getdate()
                start_valid = (
                    not offer.valid_from
                    or today >= getdate(offer.valid_from)
                )
                end_valid = (
                    not offer.valid_upto
                    or today <= getdate(offer.valid_upto)
                )
                if offer.auto == 1 and start_valid and end_valid:
                    is_offer_excluded = False
                    if exclude_doc:
                        for row in exclude_doc.pos_offer:
                            if row.pos_offer == offer.name:
                                if row.item and row.item == item.item.item_code:
                                    is_offer_excluded = True
                                    break
                                if row.item_group and row.item_group == item.item.item_group:
                                    is_offer_excluded = True
                                    break
                                if row.brand and row.brand == item.item.brand:
                                    is_offer_excluded = True
                                    break
                    apply_offer = False
                    if offer.apply_on == "Item Code":
                        # apply_offer = (offer.item == item.item.item_code)
                        for row in offer.apply_rule_on_item_code:
                            if row.item == item.item.item_code:
                                apply_offer = True
                                break
                    elif offer.apply_on == "Item Group":
                        apply_offer = (offer.item_group == item.item.item_group)
                    elif offer.apply_on == "Brand":
                        # apply_offer = (offer.brand == item.item.brand)
                        for row in offer.apply_brand:
                            if row.brand == item.item.brand:
                                apply_offer = True
                                break
                    elif offer.apply_on == "Transaction":
                        apply_offer = True
                    if not is_offer_excluded and apply_offer and offer.discount_percentage:
                        discount_amount = (
                            original_price * offer.discount_percentage / 100
                        )
                        sale_price = original_price - discount_amount
                        # frappe.log_error(
                        #     "Offer Applied",
                        #     f"""
                        #     Item: {item.item.item_code}
                        #     Offer: {offer.name}
                        #     Original: {original_price}
                        #     Discount: {offer.discount_percentage}%
                        #     Sale Price: {sale_price}
                        #     """
                        # )
            self._tracked_push(product_id, "price", regular_price=str(round(original_price, 2)), sale_price=str(round(sale_price, 2)))
            # frappe.log_error(
            #     "Price Synced",
            #     f"Item: {item.item.item_code}, Regular: {original_price}, Sale: {sale_price}"
            # )
        except Exception as e:
            frappe.log_error("Price sync failed", str(e))
        # # 🏷 Sync Price
        # try:
        #     price_doc = frappe.get_all(
        #         "Item Price",
        #         filters={"item_code": item.item.item_code, "price_list": "Standard Selling"},
        #         fields=["price_list_rate"],
        #         limit=1
        #     )

        #     price = price_doc[0].price_list_rate if price_doc else 0.0
        #     self.push_wc_product(
        #         product_id,
        #         regular_price=str(price),
        #         _price=str(price)
        #     )

        #     frappe.log_error(
        #         "Price synced",
        #         f"Item: {item.item.item_code}, Regular & Sale Price: {price}"
        #     )

        # except Exception as e:
        #     frappe.log_error("Price sync failed", str(e))

        # push is spare parts or not
        is_spare_part = False
        vin_required=item.item.custom_vin_required
        if vin_required==1:
            is_spare_part=True
        # compatibility_entries = item.item.custom_compatibility or []

        # if compatibility_entries:
        #     is_spare_part = True
        # 📦 Pack options: Item Pack Option table -> WooCommerce meta "adv_pack_options" (JSON).
        # Row: name, qty, discount (%), price (TOTAL for the pack, same tax basis as
        # Item Price; 0 = not set). WooCommerce prices each pack as:
        #   price > 0  -> price
        #   else       -> qty x product price x (1 - discount/100)
        # Sent with mark_spare_part in one call (no extra API request). An empty
        # list clears the meta, so packs removed in ERP also disappear on the site.
        try:
            pack_rows = build_pack_rows(item.item)
        except Exception as e:
            frappe.log_error("Pack options build failed", f"{item.item.item_code}: {e}")
            pack_rows = None  # don't touch the Woo value if we couldn't read the table

        spare_meta = [{"key": "mark_spare_part", "value": "1" if is_spare_part else "0"}]
        if pack_rows is not None:
            spare_meta.append({
                "key": "adv_pack_options",
                "value": json.dumps(pack_rows, ensure_ascii=False) if pack_rows else "",
            })
        self._tracked_push(product_id, "spare_part", meta=spare_meta)

        
        # ✅ Build compatibility data dynamically from ERPNext child table
        meta_data, count = self.build_compatibility_data(item.item.item_code)
        if count > 0:
            meta_data["add_compactable_details"] = str(count)
            meta_data["_add_compactable_details"] = "field_68e38a56a4d82"
            self._tracked_push(product_id, "compatibility", meta=meta_data)

            # frappe.log_error("Compatibility Synced",
            #                 f"Item: {item.item.item_name}, Total Rows: {count}")
        else:
            frappe.log_error("No Compatibility Found", item.item.item_name)
            
            
        # ✅ Universal Product (ACF True/False)
        is_universal = "1" if count == 0 else "0"
        # frappe.log_error("is_universal",is_universal)
        self._tracked_push(product_id, "universal_product", meta={"universal_product": is_universal, "_universal_product": "field_69cf69755b698"})
        
        # # --- Push product categories ---
        categories = []

        try:
            sub_cat = (item.item.sub_category or "").strip()
            main_cat = (item.item.category or "").strip()
            if sub_cat:
                # the sub-category's own Main Category decides the parent on the website
                main_cat = frappe.db.get_value("Sub Category", sub_cat, "custom_main_category") or main_cat
            if main_cat:
                main_id = self.resolve_wc_category(main_cat)
                if main_id:
                    categories.append({"id": main_id})
                    if sub_cat and sub_cat.lower() != main_cat.lower():
                        sub_id = self.resolve_wc_category(main_cat, sub_cat)
                        if sub_id and sub_id != main_id:
                            categories.append({"id": sub_id})
        except Exception:
            categories = []  # leave the product's categories untouched on any error
            self._push_log.append({"ok": False, "status": "category error", "product_id": product_id, "field": "categories"})
            frappe.log_error("WooCommerce category resolve failed",
                             f"{item.item.item_code}\n{frappe.get_traceback()}")
        if categories:
            try:
                self._tracked_push(product_id, "categories", categories=categories)
                # frappe.log_error(
                #     "Categories Synced",
                #     f"Item: {item.item.item_name}, Categories: {categories}"
                # )
            except Exception:
                frappe.log_error(
                    "❌ Failed to sync categories ",
                    f"{item.item.item_name}\n{frappe.get_traceback()}"
                )
        
        # Push offer_category
        offer_categories = []
        for offer in item.item.custom_offer_categories or []:
            offer_name = offer.offer_name
            offer_id = self.get_or_create_wc_offer_category(offer_name)
            # None means the term doesn't exist in WooCommerce yet. Appending it
            # would make the list truthy and push a null term, clearing the rest.
            if offer_id:
                offer_categories.append(offer_id)
            
        # Only push when ERP actually has offer categories for this item.
        # WooCommerce treats the list as a REPLACE, so an empty list would
        # strip promo tags curated on the WordPress side.
        if offer_categories:
            self._tracked_push(product_id, "offer_category", offer_category=offer_categories)
            # frappe.log_error("offer category pushed",offer_categories)
        
        #  Sync "Bought Together" Items
        try:
            current_item_code = item.item.item_code
            wc_ids=[]
            invoices = frappe.get_all(
                "Sales Invoice Item",
                filters={"item_code": current_item_code, "parenttype": "Sales Invoice"},
                fields=["parent"],
                distinct=True,
                order_by="modified desc",
                limit=1000
            )

            if invoices:
                invoice_names = [inv.parent for inv in invoices]
                items = frappe.get_all(
                    "Sales Invoice Item",
                    filters={"parent": ["in", invoice_names], "item_code": ["!=", current_item_code]},
                    fields=["item_code"]
                )

                from collections import Counter
                item_counts = Counter([i.item_code for i in items])
                top_items = [code for code, _ in item_counts.most_common(3)]

                if top_items:
                    wc_ids = []
                    for code in top_items:
                        wc_id = frappe.db.get_value(
                            "Item WooCommerce Server",
                            {"parent": code, "woocommerce_id": ["is", "set"]},
                            "woocommerce_id"
                        )
                        if wc_id:
                            wc_ids.append(str(wc_id))

                    if wc_ids:
                        self._tracked_push(product_id, "bought_together", bundle_product_items=wc_ids)
                        # frappe.log_error(
                        #     "✅ Bought Together Synced",
                        #     f"Item: {current_item_code}, Bundle Product Items: {wc_ids}"
                        # )

            if not invoices or not wc_ids:
                random_items = frappe.db.sql(
                    """SELECT parent, woocommerce_id
                       FROM `tabItem WooCommerce Server`
                       WHERE IFNULL(woocommerce_id, '') != ''
                       ORDER BY RAND()
                       LIMIT 3""",
                    as_dict=True,
                )

                if random_items:
                    wc_ids = [str(i["woocommerce_id"]) for i in random_items if i.get("woocommerce_id")]
                    self._tracked_push(product_id, "bought_together_random", bundle_product_items=wc_ids)
                    # frappe.log_error(
                    #     " No invoices found — pushed random Bought Together items",
                    #     f"Item: {current_item_code}, Random Bundle Product Items: {wc_ids}"
                    # )
                else:
                    frappe.log_error(" No random items available for Bought Together fallback", current_item_code)

        except Exception as e:
            frappe.log_error("❌ Bought Together Sync Failed", str(e))
        
        # push description
        self._tracked_push(product_id, "description_final", description=description_text, short_description=short_description)

        # ✅ push manufacturer brand
        brand = item.item.brand or ""
        # frappe.log_error("brand",brand)
        if brand:
            self._tracked_push(product_id, "brand", meta={"manufacturer_brand": brand, "_manufacturer_brand": "field_69ce4ef9cd32d"})
        # ✅ Rebuild woosb_ids for bundle products
        if frappe.db.exists("Product Bundle", {"new_item_code": item.item.item_code}):
            try:
                bundle_name = frappe.db.get_value(
                    "Product Bundle",
                    {"new_item_code": item.item.item_code},
                    "name"
                )
                bundle_doc = frappe.get_doc("Product Bundle", bundle_name)
                self.ensure_children_synced(bundle_doc)
                woosb_ids = {}
                for idx, bi in enumerate(bundle_doc.items):
                    wc_id = frappe.db.get_value(
                        "Item WooCommerce Server",
                        {"parent": bi.item_code},
                        "woocommerce_id"
                    )
                    if wc_id:
                        woosb_ids[f"k{idx}"] = {
                            "id": str(wc_id),
                            "sku": bi.item_code,
                            "qty": str(int(bi.qty or 1)),
                            "min": "",
                            "max": ""
                        }
                if woosb_ids:
                    self._tracked_push(product_id, "woosb_ids", meta=[{"key": "woosb_ids", "value": woosb_ids}])
                # Use the bundle's OWN (ERP) price and stock, not the woosb
                # children-derived values. Without woosb_manage_stock the plugin
                # recomputes bundle stock as a company-wide min over the children,
                # overriding the per-branch buildable figure ERP pushes.
                self._tracked_push(product_id, "woosb_fixed_price",
                                   meta={"woosb_disable_auto_price": "on",
                                         "woosb_manage_stock": "on"})
            except Exception as e:
                frappe.log_error("woosb_ids rebuild failed", str(e))

        # ✅ Sync Kit Options (Position / Side / Type)
        # ✅ Sync Kit Options (Position / Side / Type)
        if frappe.db.exists("Product Bundle", {"new_item_code": item.item.item_code}):
            self.sync_kit_options(item, product_id)

        # ✅ Log sync result to Woo Sync Log
        duration = time.time() - self._sync_start
        self.log_sync_result(
            item.item.item_code,
            product_id,
            self._push_log,
            trigger=getattr(self, "_sync_trigger", "Manual"),
            duration=duration
        )
            
    import re
    def contains_arabic(self,text):
        return bool(re.search(r'[\u0600-\u06FF]', text))

    def extract_english(self, text):
        eng = re.findall(r"[A-Za-z0-9\-\/\(\)\[\]\'\"\.\,\&\+\s]+", text)
        eng_clean = " ".join(eng).strip()
        if re.fullmatch(r"[-\/\(\)\[\]\'\"\.\,\&\+\s]*", eng_clean):
            return ""

        return eng_clean
    def get_woo_name(self, item_doc):
        """Website name: Woo Name (Arabic), else Item Name, else the Product Bundle
        description. A value that is just the item code counts as missing."""
        code = (item_doc.item_code or "").strip()

        def usable(value):
            value = re.sub(r"_x000[dD]_", "", value or "").strip()
            return "" if (not value or value == code) else value

        name = usable(item_doc.custom_woo_name__arabic)
        if not name:
            name = usable(self.clean_product_name(item_doc.item_name or ""))
        if not name and code:
            from frappe.utils import strip_html
            desc = frappe.db.get_value("Product Bundle", {"new_item_code": code}, "description")
            name = usable(" ".join(strip_html(desc or "").split()))
        return name or code

    def get_woo_name(self, item_doc):
        """Website name: Woo Name (Arabic), else Item Name, else the Product Bundle
        description. A value that is just the item code counts as missing."""
        code = (item_doc.item_code or "").strip()

        def usable(value):
            value = re.sub(r"_x000[dD]_", "", value or "").strip()
            return "" if (not value or value == code) else value

        name = usable(item_doc.custom_woo_name__arabic)
        if not name:
            raw = item_doc.item_name or ""
            # an Arabic item name is kept whole (clean_product_name would keep only its English words)
            name = usable(raw if self.contains_arabic(raw) else self.clean_product_name(raw))
        if not name and code:
            from frappe.utils import strip_html
            desc = frappe.db.get_value("Product Bundle", {"new_item_code": code}, "description")
            name = usable(" ".join(strip_html(desc or "").split()))
        return name or code

    def clean_product_name(self, name):
        name = name.strip()
        english_part = self.extract_english(name)
        has_arabic = self.contains_arabic(name)
        if has_arabic and not english_part:
            return name
        if english_part and has_arabic:
            return english_part
        if english_part:
            return english_part
        return name
      
    # description from compatability        
    def build_item_description(self, item_code):
        item = frappe.get_doc("Item", item_code)
        lines = []

        title = item.item_name or item.item_code
        lines.append(title)

        meta_data, count = self.build_compatibility_data(item_code)

        if count == 0:
            return "\n".join(lines)

        for i in range(count):
            brand = meta_data.get(f"add_compactable_details_{i}_brand", "")
            model = meta_data.get(f"add_compactable_details_{i}_model", "")
            years = meta_data.get(f"add_compactable_details_{i}_years", "")

            part_line = (
                f"Brand - {brand}&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;"
                f"Model - {model}&nbsp;&nbsp;&nbsp;- {years}"
            )

            lines.append(part_line)

        return "\n".join(lines)


    # Trnslation of arabic to english        
    def translate_text(self, text):
        '''Arabic name for an English ERP value, from the Translation list (Arabic rows first).'''
        if not text:
            return ""
        translated = frappe.db.get_value(
            "Translation",
            {"source_text": text, "language": ["like", "ar%"]},
            "translated_text",
            order_by="modified desc",
        ) or frappe.db.get_value(  # fallback: rows saved without an Arabic language code
            "Translation", {"source_text": text}, "translated_text", order_by="modified desc"
        )
        return (translated or text).strip()

          
    # compatability      
    def build_compatibility_data(self, item_code):
        meta_data = {}
        compatibility_entries = []

        main_item = frappe.get_doc("Item", item_code)
        main_compat = main_item.get("custom_compatibility") or []

        is_bundle = frappe.db.exists("Product Bundle", {"new_item_code": item_code})

        if is_bundle:
            if not main_compat:
                # frappe.log_error("Bundle without comp")
                bundle = frappe.get_doc("Product Bundle", {"new_item_code": item_code})

                for child in bundle.items:
                    child_item = frappe.get_doc("Item", child.item_code)
                    child_compat = child_item.get("custom_compatibility") or []

                    if child_compat:
                        compatibility_entries.extend(child_compat)
            else:
                compatibility_entries = main_compat
        else:
            compatibility_entries = main_compat

        if not compatibility_entries:
            return {}, 0
        for index, row in enumerate(compatibility_entries):
            expanded_years = ""
            if row.years:
                try:
                    expanded_years = ",".join(expand_years(row.years))
                except Exception as e:
                    frappe.log_error("Error expanding years", f"{row.years} | {e}")

            # brand = self.translate_text(row.brand or "")
            # model = self.translate_text(row.model or "")
            # fuel = self.translate_text(row.fuel or "")

            # meta_data[f"add_compactable_details_{index}_brand"] = brand
            # meta_data[f"add_compactable_details_{index}_model"] = model
            meta_data[f"add_compactable_details_{index}_brand"] = row.brand or ""
            meta_data[f"add_compactable_details_{index}_model"] = row.model or ""
            meta_data[f"add_compactable_details_{index}_years"] = expanded_years
            # meta_data[f"add_compactable_details_{index}_variant"] = fuel
            meta_data[f"add_compactable_details_{index}_variant"] = row.fuel or ""
            meta_data[f"add_compactable_details_{index}_engine_size"] = row.engine_size or ""

        return meta_data, len(compatibility_entries)





            
    def _cat_fields(self, doctype):
        '''(arabic_field, woo_id_field) that exist on Category / Sub Category, or None.'''
        cache = self.__dict__.setdefault("_cat_field_cache", {})
        if doctype not in cache:
            meta = frappe.get_meta(doctype)
            pick = lambda names: next((f for f in names if meta.has_field(f)), None)
            cache[doctype] = (pick(["custom_arabic_name", "custom_name_ar"]),
                              pick(["custom_woo_id", "custom_woo_category_id"]))
        return cache[doctype]

    def resolve_wc_category(self, main_cat, sub_cat=""):
        '''ERP Category / Sub Category -> WooCommerce product category id.
        1. Woo ID stored on the ERP record -> use it.
        2. Else find/create by Arabic Name (or the translated name, as before) under the right
           parent, and store the id on the record so it is reused from then on.'''
        doctype, docname = ("Sub Category", sub_cat) if sub_cat else ("Category", main_cat)
        ar_f, woo_f = self._cat_fields(doctype)
        rec = frappe.db.get_value(doctype, docname, ["name"] + [f for f in (ar_f, woo_f) if f], as_dict=True)
        if not rec:
            return None
        stored = rec.get(woo_f) if woo_f else None
        if stored and str(stored).strip().isdigit() and int(stored) > 0:
            return int(stored)

        parent_id = 0
        if sub_cat:
            parent_id = self.resolve_wc_category(main_cat)
            if not parent_id:
                return None  # never create a sub-category at top level
        name = ((rec.get(ar_f) if ar_f else "") or "").strip() or self.translate_text(rec.name)
        wc_id = self.get_or_create_wc_category(name, parent_id)
        if wc_id and woo_f:
            frappe.db.set_value(doctype, rec.name, woo_f, int(wc_id), update_modified=False)
            frappe.db.commit()
        return wc_id

    def get_or_create_wc_category(self, name, parent_id=0):
        '''Find a category by exact name UNDER THIS PARENT, else create it.'''
        name = (name or "").strip()
        parent_id = int(parent_id or 0)
        if not name or not self.wcapi:
            return None
        cache = self.__dict__.setdefault("_wc_cat_cache", {})
        key = (name.lower(), parent_id)
        if key in cache:
            return cache[key]
        try:
            found = self.wcapi.get(
                "products/categories",
                params={"search": name, "parent": parent_id, "per_page": 100},
            ).json()
            for cat in (found if isinstance(found, list) else []):
                if html.unescape(cat.get("name") or "").strip().lower() == name.lower():
                    cache[key] = cat["id"]
                    return cat["id"]

            res = self.wcapi.post("products/categories", {"name": name, "parent": parent_id}).json()
            # a "term_exists" error still returns the existing id
            wc_id = res.get("id") or (res.get("data") or {}).get("resource_id")
            if not wc_id:
                frappe.log_error("WooCommerce category not created", f"{name} (parent {parent_id})\n{res}")
                return None
            cache[key] = wc_id
            return wc_id
        except Exception:
            frappe.log_error("WooCommerce category lookup failed",
                             f"{name} (parent {parent_id})\n{frappe.get_traceback()}")
            return None
    
    def get_or_create_wc_offer_category(self, name):
        import requests, re, unicodedata

        """Fetch existing offer categories from custom taxonomy wp/v2/offer_category"""
        try:
            # Normalize input name into slug form, e.g. "New Arrivals" → "new-arrivals"
            def slugify(value):
                value = unicodedata.normalize('NFKD', value)
                value = value.encode('ascii', 'ignore').decode('utf-8')
                value = re.sub(r'[^a-zA-Z0-9]+', '-', value)
                return value.strip('-').lower()

            search_slug = slugify(name)
            servers = frappe.get_all(
                "WooCommerce Server",
                fields=["woocommerce_server_url", "api_consumer_key", "api_consumer_secret", "enable_sync"],
                filters={"enable_sync": 1},
                limit=1
            )
            if servers and len(servers) > 0:
                server = servers[0] if isinstance(servers[0], dict) else servers[0].as_dict()  
                wc_base_url = server.get("woocommerce_server_url", "").rstrip("/")
                
            # url = f"https://demo.mrkbatx.com/wp-json/wp/v2/offer_category?search={search_slug}"
            url = f"{wc_base_url}/wp-json/wp/v2/offer_category?search={search_slug}"
            # frappe.log_error("url for create category",url)
            response = requests.get(url, auth=(self.consumer_key, self.consumer_secret))

            existing = response.json()
            # frappe.log_error("existing_offer_categories", existing)

            for cat in existing:
                cat_name = cat.get("name", "").strip().lower()
                cat_slug = cat.get("slug", "").strip().lower()

                # Match either by name or slug
                if cat_name == name.lower() or cat_slug == search_slug:
                    # frappe.log_error(f"Matched offer category '{name}' to ID {cat['id']}", "")
                    return cat["id"]

            frappe.log_error(f"Offer category '{name}' not found. Manual creation needed.", "")
            return None

        except Exception as e:
            frappe.log_error(f"Error fetching offer categories: {e}")
            return None
        

    def create_woocommerce_product(self, item: ERPNextItemToSync) -> None:
        """
        Create the WooCommerce Product with fields from its corresponding ERPNext Item.
        Fully robust against missing data and ensures wc_product is always valid.
        """
        wc_product = None
        is_bundle = frappe.db.exists("Product Bundle", {"new_item_code": item.item.item_code})
        if is_bundle:
            # frappe.log_error("its a bundle")
            self.create_bundle_product(item, getattr(item.item_woocommerce_server, "woocommerce_id", None))
            return
        # Attempt to get existing WooCommerce Product if it exists
        try:
            if item.item_woocommerce_server.woocommerce_id:
                wc_product = frappe.get_doc(
                    "WooCommerce Product",
                    {"woocommerce_id": item.item_woocommerce_server.woocommerce_id}
                )
        except Exception as e:
            frappe.log_error(f"Failed to get existing WooCommerce Product: {e}")

        # If no existing product, create a new one
        if not wc_product:
            wc_product = frappe.get_doc({"doctype": "WooCommerce Product"})
            wc_product.type = "simple"
            wc_product.status= "publish"

            # Handle variable products (with variants)
            if item.item.has_variants:
                wc_product.type = "variable"
                attributes_list = []
                for row in item.item.attributes:
                    try:
                        item_attr = frappe.get_doc("Item Attribute", row.attribute)
                        options = [val.attribute_value for val in item_attr.item_attribute_values]
                        attributes_list.append({
                            "name": row.attribute,
                            "slug": row.attribute.lower().replace(" ", "_"),
                            "visible": True,
                            "variation": True,
                            "options": options,
                        })
                    except Exception as e:
                        frappe.log_error(f"Error loading attribute {row.attribute}: {e}")
                wc_product.attributes = json.dumps(attributes_list)
                
        raw_name = item.item.item_name
        clean_name = self.get_woo_name(item.item)
        if not clean_name:
            clean_name = self.clean_product_name(raw_name)
        if wc_product.woocommerce_name != clean_name:
            wc_product.woocommerce_name = clean_name[:140]
        wc_product.woocommerce_server = item.item_woocommerce_server.woocommerce_server
        wc_product.regular_price = get_item_price_rate(item) or "0"
        try:
            self.set_product_fields(wc_product, item)
        except Exception as e:
            frappe.log_error(f"Failed to set product fields: {e}")
        if not wc_product.name:
            wc_product.insert()
        self.woocommerce_product = wc_product
        wc_product.id=wc_product.woocommerce_id
        try:
            # Store the new Woo ID on the link row directly. Saving the whole Item ran every
            # Item validation, and one unrelated invalid field lost the ID -> the next sync
            # created a second product for the same item.
            item.item_woocommerce_server.woocommerce_id = wc_product.woocommerce_id
            frappe.db.set_value(
                "Item WooCommerce Server",
                item.item_woocommerce_server.name,
                "woocommerce_id",
                wc_product.woocommerce_id,
                update_modified=False,
            )
            frappe.db.commit()
        except Exception as e:
            frappe.log_error(f"Failed to update ERPNext item with WC ID: {e}")  
        try:
            self.update_woocommerce_product(self.woocommerce_product, item)
        except Exception as e:
            frappe.log_error("Failed to update WooCommerce product after creation", str(e))
        self.set_sync_hash()


    def create_item(self, wc_product: WooCommerceProduct) -> None:
        """
        Create an ERPNext Item from the given WooCommerce Product
        """
        return # added bcs no need to sync from woo-to-erp
  
        wc_server = frappe.get_cached_doc("WooCommerce Server", wc_product.woocommerce_server)

        # Create Item
        item = frappe.new_doc("Item")

        # Handle variants' attributes
        if wc_product.type in ["variable", "variation"]:
            self.create_or_update_item_attributes(wc_product)
            wc_attributes = json.loads(wc_product.attributes)
            for wc_attribute in wc_attributes:
                row = item.append("attributes")
                row.attribute = wc_attribute["name"]
                if wc_product.type == "variation":
                    row.attribute_value = wc_attribute["option"]
        # Handle variants
        if wc_product.type == "variable":
            item.has_variants = 1

        if wc_product.type == "variation":
            # Check if parent exists
            woocommerce_product_name = generate_woocommerce_record_name_from_domain_and_id(
                wc_product.woocommerce_server, wc_product.parent_id
            )
            parent_item, parent_wc_product = run_item_sync(
                woocommerce_product_name=woocommerce_product_name
            )
            item.variant_of = parent_item.item_code

        item.item_code = (
            wc_product.sku
            if wc_server.name_by == "Product SKU" and wc_product.sku
            else str(wc_product.woocommerce_id)
        )
        item.stock_uom = wc_server.uom or _("Nos")
        item.item_group = wc_server.item_group
        item.item_name = wc_product.woocommerce_name
        row = item.append("woocommerce_servers")
        row.woocommerce_id = wc_product.woocommerce_id
        row.woocommerce_server = wc_server.name
        item.flags.ignore_mandatory = True
        item.flags.created_by_sync = True

        if wc_server.enable_image_sync:
            wc_product_images = json.loads(wc_product.images)
            if len(wc_product_images) > 0:
                item.image = wc_product_images[0]["src"]

        modified, item = self.set_item_fields(item=item)
        item.flags.created_by_sync = True

        item.insert()

        self.item = ERPNextItemToSync(
            item=item,
            item_woocommerce_server_idx=next(
                iws.idx
                for iws in item.woocommerce_servers
                if iws.woocommerce_server == wc_product.woocommerce_server
            ),
        )

        self.set_sync_hash()

    def create_or_update_item_attributes(self, wc_product: WooCommerceProduct):
        """
        Create or update an Item Attribute
        """
        if wc_product.attributes:
            wc_attributes = json.loads(wc_product.attributes)
            for wc_attribute in wc_attributes:
                if frappe.db.exists("Item Attribute", wc_attribute["name"]):
                    item_attribute = frappe.get_doc("Item Attribute", wc_attribute["name"])
                else:
                    item_attribute = frappe.get_doc(
                        {"doctype": "Item Attribute", "attribute_name": wc_attribute["name"]}
                    )
                options = (
                    wc_attribute["options"] if wc_product.type == "variable" else [wc_attribute["option"]]
                )

                if len(item_attribute.item_attribute_values) == 0 or (
                    len(item_attribute.item_attribute_values) > 0
                    and set(options) != set([val.attribute_value for val in item_attribute.item_attribute_values])
                ):
                    item_attribute.item_attribute_values = []
                    for option in options:
                        row = item_attribute.append("item_attribute_values")
                        row.attribute_value = option
                        row.abbr = option.replace(" ", "")

                item_attribute.flags.ignore_mandatory = True
                if not item_attribute.name:
                    item_attribute.insert()
                else:
                    item_attribute.save()

    def set_item_fields(self, item: Item) -> Tuple[bool, Item]:
        """
        If there exist any Field Mappings on `WooCommerce Server`, attempt to synchronise their values from
        WooCommerce to ERPNext
        """
        item_dirty = False
        if item and self.woocommerce_product:
            wc_server = frappe.get_cached_doc(
                "WooCommerce Server", self.woocommerce_product.woocommerce_server
            )
            if wc_server.item_field_map:
                woocommerce_product_dict = (
                    self.woocommerce_product.deserialize_attributes_of_type_dict_or_list(
                        self.woocommerce_product.to_dict()
                    )
                )
                for map in wc_server.item_field_map:
                    erpnext_item_field_name = map.erpnext_field_name.split(" | ")

                    # We expect woocommerce_field_name to be valid JSONPath
                    jsonpath_expr = parse(map.woocommerce_field_name)
                    woocommerce_product_field_matches = jsonpath_expr.find(woocommerce_product_dict)

                    setattr(item, erpnext_item_field_name[0], woocommerce_product_field_matches[0].value)
                    item_dirty = True
        return item_dirty, item

    def set_product_fields(
        self, woocommerce_product: WooCommerceProduct, item: ERPNextItemToSync
    ) -> Tuple[bool, WooCommerceProduct]:
        """
        If there exist any Field Mappings on `WooCommerce Server`, attempt to synchronise their values from
        ERPNext to WooCommerce

        Returns true if woocommerce_product was changed
        """
        wc_product_dirty = False
        if item and woocommerce_product:
            wc_server = frappe.get_cached_doc("WooCommerce Server", woocommerce_product.woocommerce_server)
            if wc_server.item_field_map:

                # Deserialize the WooCommerce Product's list and dict fields because we want to potentially perform
                # in-place updates on the whole dict using jsonpath-ng. Use the existing class method for this.
                wc_product_with_deserialised_fields = (
                    woocommerce_product.deserialize_attributes_of_type_dict_or_list(woocommerce_product)
                )

                for map in wc_server.item_field_map:
                    erpnext_item_field_name = map.erpnext_field_name.split(" | ")
                    erpnext_item_field_value = getattr(item.item, erpnext_item_field_name[0])

                    # We expect woocommerce_field_name to be valid JSONPath
                    jsonpath_expr = parse(map.woocommerce_field_name)
                    woocommerce_product_field_matches = jsonpath_expr.find(wc_product_with_deserialised_fields)

                    if len(woocommerce_product_field_matches) == 0:
                        if woocommerce_product.name:
                            # We're strict about existing WooCommerce Products, the field should exist
                            raise ValueError(
                                _("Field <code>{0}</code> not found in WooCommerce Product {1}").format(
                                    map.woocommerce_field_name, woocommerce_product.name
                                )
                            )
                        else:
                            # For new WooCommerce Products, the nested field may not exist yet, so don't stop the sync
                            continue

                    # JSONPath parsing typically returns a list, we'll only take the first value
                    woocommerce_product_field_value = woocommerce_product_field_matches[0].value

                    if erpnext_item_field_value != woocommerce_product_field_value:
                        jsonpath_expr.update(wc_product_with_deserialised_fields, erpnext_item_field_value)
                        wc_product_dirty = True

                if wc_product_dirty:
                    woocommerce_product = woocommerce_product.serialize_attributes_of_type_dict_or_list(
                        wc_product_with_deserialised_fields
                    )

        return wc_product_dirty, woocommerce_product

    def set_sync_hash(self):
        """
        Set the last sync hash value using db.set_value, as it does not call the ORM triggers
        and it does not update the modified timestamp (by using the update_modified parameter)
        """
        frappe.db.set_value(
            "Item WooCommerce Server",
            self.item.item_woocommerce_server.name,
            "woocommerce_last_sync_hash",
            self.woocommerce_product.woocommerce_date_modified,
            update_modified=False,
        )
        frappe.db.set_value(
            "Item WooCommerce Server",
            self.item.item_woocommerce_server.name,
            "enabled",
            1,
            update_modified=False,
        )
    def ensure_children_synced(self, bundle_doc):
        """
        Ensure every child item of a bundle exists in WooCommerce (has an ID).
        Syncs any child missing a woocommerce_id so the bundle can reference it.
        Skips children that are themselves bundles (avoids recursion).
        """
        from woocommerce_fusion.tasks.sync_items import run_item_sync
        for row in bundle_doc.items:
            child_code = row.item_code
            wc_id = frappe.db.get_value(
                "Item WooCommerce Server", {"parent": child_code}, "woocommerce_id"
            )
            if wc_id:
                continue
            # don't recurse into nested bundles
            if frappe.db.exists("Product Bundle", {"new_item_code": child_code}):
                continue
            try:
                run_item_sync(item_code=child_code, enqueue=False)
            except Exception:
                frappe.log_error(
                    "Bundle child sync failed",
                    f"{child_code}\n{frappe.get_traceback()}"
                )
    def sync_kit_options(self, item, product_id):
        """Sync kit Position/Side/Type options to WooCommerce ACF meta"""
        try:
            bundle_name = frappe.db.get_value(
                "Product Bundle",
                {"new_item_code": item.item.item_code},
                "name"
            )
            if not bundle_name:
                return

            bundle_doc = frappe.get_doc("Product Bundle", bundle_name)
            self.ensure_children_synced(bundle_doc)
            valid_rows = []

            for row in bundle_doc.items:
                # Read option fields — support both custom_ prefixed and plain fieldnames
                position  = row.get("custom_position") or row.get("position") or ""
                side      = row.get("custom_side") or row.get("side") or ""
                opt_type  = row.get("custom_type") or row.get("type") or ""
                pack_size = row.get("custom_pack_size") or row.get("pack_size") or 0
                qty       = row.get("qty") or 0

                wc_id = frappe.db.get_value(
                    "Item WooCommerce Server",
                    {"parent": row.item_code},
                    "woocommerce_id"
                )

                # TEMP DIAGNOSTIC — remove after confirming
                if False: frappe.log_error(
                    "Kit Options DEBUG",
                    f"{bundle_name} | {row.item_code} | pos={position!r} side={side!r} "
                    f"type={opt_type!r} pack={pack_size!r} | wc_id={wc_id}"
                )

                # Skip rows with no options set
                if not any([position, side, opt_type, pack_size]):
                    continue
                if not wc_id:
                    continue

                valid_rows.append({
                    "wc_id":     int(wc_id),
                    "position":  position,
                    "side":      side,
                    "type":      opt_type,
                    "pack_size": int(pack_size) if pack_size else 0,
                    "qty":       int(qty) if qty else 0,
                })

            if not valid_rows:
                # frappe.log_error("Kit Options: No valid rows", item.item.item_code)
                return

            # ── Arabic translation map ──
            position_ar = {
                "Front": "أمامي", "Rear": "خلفي",
                "Upper": "علوي", "Lower": "سفلي",
                "Upper Front": "علوي أمامي", "Upper Rear": "علوي خلفي",
                "Lower Front": "سفلي أمامي", "Lower Rear": "سفلي خلفي",
                "Center": "مركزي", "Top": "علوي",
                "Bottom": "سفلي", "Middle": "وسطي",
                "Consumables": "مستهلكات",
                "Accessories": "ملحقات",
                "Front Rear": "أمامي خلفي",
            }
            side_ar = {
                "Left": "يسار", "Right": "يمين",
                "Driver Side": "جانب السائق",
                "Passenger Side": "جانب الراكب",
            }
            type_ar = {
                "Inner": "داخلي", "Outer": "خارجي",
                "Complete Set": "طقم كامل", "Full Kit": "طقم كامل",
                "Pair": "زوج", "Single": "قطعة واحدة",
                "Long": "طويل", "Short": "قصير",
                "Primary": "رئيسي", "Secondary": "ثانوي",
                "Head": "رأس", "Block": "بلوك",
                "Intake": "سحب", "Exhaust": "عادم",
            }

            # ── Build ACF repeater meta for kit PARENT ──
            meta = {
                "kit_variants":  len(valid_rows),
                "_kit_variants": "field_kit_variants",
                # WordPress skips updated_post_meta when the value is unchanged, so
                # an unchanged row count meant the translator never re-ran and the
                # English twin kept references to deleted products. This marker
                # always differs, forcing the re-map on every kit sync.
                "kit_variants_sync": frappe.utils.now(),
                "adv_hide_full_kit": "1" if frappe.db.get_value("Product Bundle", {"new_item_code": item.item.item_code}, "custom_dont_show_full_kit_on_portal") else "0",
            }
            for idx, row in enumerate(valid_rows):
                meta[f"kit_variants_{idx}_option_position"]  = (position_ar.get(row["position"]) or self.translate_text(row["position"]))
                meta[f"_kit_variants_{idx}_option_position"] = "field_kit_variant_position"
                meta[f"kit_variants_{idx}_option_side"]      = (side_ar.get(row["side"]) or self.translate_text(row["side"]))
                meta[f"_kit_variants_{idx}_option_side"]     = "field_kit_variant_side"
                meta[f"kit_variants_{idx}_option_pack_size"]  = str(row["pack_size"]) if row["pack_size"] else ""
                meta[f"_kit_variants_{idx}_option_pack_size"] = "field_kit_variant_pack_size"
                meta[f"kit_variants_{idx}_qty"]  = str(row["qty"]) if row.get("qty") else ""
                meta[f"_kit_variants_{idx}_qty"] = "field_kit_variant_qty"
                meta[f"kit_variants_{idx}_variant_product"]  = str(row["wc_id"])
                meta[f"_kit_variants_{idx}_variant_product"] = "field_kit_variant_product"
                meta[f"kit_variants_{idx}_option_type"]  = (type_ar.get(row["type"]) or self.translate_text(row["type"]))
                meta[f"_kit_variants_{idx}_option_type"] = "field_kit_variant_type"

            # Push to kit parent product
            # frappe.log_error("Kit Options: Pushing to parent", f"product_id={product_id}, meta={meta}")
            self.push_wc_product(product_id, meta=meta)
            # frappe.log_error("Kit Options Synced", f"Kit: {item.item.item_code}, Rows: {valid_rows}")

            # ── Push part_of_kit + option type/pack size to each CHILD product ──
            for row in valid_rows:
                self.push_wc_product(
                    row["wc_id"],
                    meta={
                        "part_of_kit":  str(product_id),
                        "_part_of_kit": "field_part_of_kit",
                        "kit_option_type": row.get("type") or "",          # English: Bundle / Pair / Pair & Bundle / ""
                        "kit_option_pack_size": str(row.get("pack_size") or 0),
                    }
                )

        except Exception as e:
            frappe.log_error("Kit options sync failed", frappe.get_traceback())
        


def get_list_of_wc_products(
    item: Optional[ERPNextItemToSync] = None, date_time_from: Optional[datetime] = None
) -> List[WooCommerceProduct]:
    """
    Fetches a list of WooCommerce Products within a specified date range or linked with an Item, using pagination.

    At least one of date_time_from, item parameters are required
    """
    if not any([date_time_from, item]):
        raise ValueError("At least one of date_time_from or item parameters are required")

    wc_records_per_page_limit = 100
    page_length = wc_records_per_page_limit
    new_results = True
    start = 0
    filters = []
    wc_products = []
    servers = None

    if date_time_from:
        filters.append(["WooCommerce Product", "date_modified", ">", date_time_from])
    if item:
        filters.append(["WooCommerce Product", "id", "=", item.item_woocommerce_server.woocommerce_id])
        servers = [item.item_woocommerce_server.woocommerce_server]

    while new_results:
        woocommerce_product = frappe.get_doc({"doctype": "WooCommerce Product"})
        new_results = woocommerce_product.get_list(
            args={
                "filters": filters,
                "page_lenth": page_length,
                "start": start,
                "servers": servers,
                "as_doc": True,
            }
        )
        for wc_product in new_results:
            wc_products.append(wc_product)
        start += page_length
        if len(new_results) < page_length:
            new_results = []

    return wc_products


def get_item_price_rate(item: ERPNextItemToSync):
    """
    Get the Item Price if Item Price sync is enabled
    """
    # Check if the Item Price sync is enabled
    wc_server = frappe.get_cached_doc(
        "WooCommerce Server", item.item_woocommerce_server.woocommerce_server
    )
    if wc_server.enable_price_list_sync:
        item_prices = frappe.get_all(
            "Item Price",
            filters={"item_code": item.item.item_name, "price_list": wc_server.price_list},
            fields=["price_list_rate", "valid_upto"],
        )
        return next(
            (
                price.price_list_rate
                for price in item_prices
                if not price.valid_upto or price.valid_upto > now()
            ),
            None,
        )
def clear_sync_hash_and_run_item_sync(item_code: str):
    """
    Clear the last sync hash value using db.set_value, as it does not call the ORM triggers
    and it does not update the modified timestamp (by using the update_modified parameter)
    """

    iws = frappe.qb.DocType("Item WooCommerce Server")

    iwss = (
        frappe.qb.from_(iws).where(iws.enabled == 1).where(iws.parent == item_code).select(iws.name)
    ).run(as_dict=True)

    for iws in iwss:
        frappe.db.set_value(
            "Item WooCommerce Server",
            iws.name,
            "woocommerce_last_sync_hash",
            None,
            update_modified=False,
        )

    if len(iwss) > 0:
        run_item_sync(item_code=item_code, enqueue=True)

# ── Web-branch mapping: ERP warehouse -> Woo branch slug (others ignored) ──
WAREHOUSE_TO_BRANCH = {
    "Riyadh warehouse - AME":   "riyadh-1-branch",   # Masif
    "Riyadh 2 warehouse - AME": "riyadh-2-branch",   # Duraihimyah
    "Jeddah Warehouse - AME":   "jeddah-branch",
    "Khobar Warehouse - AME":   "khobar-branch",
    "Dammam Warehouse - AME":   "dammam-branch",
}

def _norm_wh(w):
    # collapse double / non-breaking spaces so ERP names match reliably
    return " ".join((w or "").replace("\xa0", " ").split())

def _branch_qty_map(item_code):
    """{branch_slug: qty} using ONLY the mapped web branches.
    Simple item: sum of positive Bin qty per branch.
    Bundle: strict per-branch buildable = min over components of
    floor(component qty in that branch / required qty)."""
    bundle_name = frappe.db.get_value("Product Bundle", {"new_item_code": item_code}, "name")
    result = {}
    if not bundle_name:
        for b in frappe.get_all("Bin", filters={"item_code": item_code},
                                fields=["warehouse", "actual_qty"]):
            slug = WAREHOUSE_TO_BRANCH.get(_norm_wh(b.warehouse))
            if slug and (b.actual_qty or 0) > 0:
                result[slug] = result.get(slug, 0) + int(b.actual_qty)
        return result
    bundle_doc = frappe.get_doc("Product Bundle", bundle_name)
    children = [(bi.item_code, int(bi.qty or 1) or 1) for bi in bundle_doc.items]
    comp = {}
    for code, req in children:
        m = {}
        for b in frappe.get_all("Bin", filters={"item_code": code},
                                fields=["warehouse", "actual_qty"]):
            slug = WAREHOUSE_TO_BRANCH.get(_norm_wh(b.warehouse))
            if slug and (b.actual_qty or 0) > 0:
                m[slug] = m.get(slug, 0) + int(b.actual_qty)
        comp[code] = m
    for slug in set(WAREHOUSE_TO_BRANCH.values()):
        buildable = None
        for code, req in children:
            avail = comp.get(code, {}).get(slug, 0)
            q = avail // req if req else 0
            buildable = q if buildable is None else min(buildable, q)
        if buildable and buildable > 0:
            result[slug] = int(buildable)
    return result

def get_erp_stock_total(item_code):
    """Sellable total for Woo = sum over the mapped web branches only."""
    return int(sum(_branch_qty_map(item_code).values()))


# ── Pack options (Item Pack Option table <-> Woo meta "adv_pack_options") ──
def build_pack_rows(item_doc):
    """Item Pack Option rows -> the list pushed to Woo as adv_pack_options, sorted by qty.
    Used by both the sync and the verification, so they always agree."""
    rows = []
    for r in (item_doc.get("custom_pack_options") or []):
        q = int(r.get("qty") or 0)
        if q <= 0:
            continue
        d = float(r.get("discount") or 0)
        p = float(r.get("price") or 0)
        rows.append({
            "name": (r.get("pack_name") or "").strip(),
            "qty": q,
            "discount": min(max(d, 0.0), 100.0),
            "price": round(max(p, 0.0), 2),
        })
    rows.sort(key=lambda x: x["qty"])
    return rows


def _normalise_pack_rows(rows):
    out = []
    for r in rows or []:
        try:
            out.append((
                str(r.get("name") or "").strip(),
                int(r.get("qty") or 0),
                round(float(r.get("discount") or 0), 2),
                round(float(r.get("price") or 0), 2),
            ))
        except (TypeError, ValueError, AttributeError):
            continue
    return sorted(out, key=lambda x: x[1])


def _pack_rows_text(rows):
    if rows is None:
        return "Unreadable value"
    if not rows:
        return "None"
    return "; ".join(
        f"{n or 'Pack'} x{q}" + (f" -{d:g}%" if d else "") + (f" @{p:.2f}" if p else "")
        for n, q, d, p in rows
    )


def compare_pack_options(item_doc, wc_meta_value):
    """Compare ERP pack table with Woo meta. Returns (match, erp_text, wc_text)."""
    erp = _normalise_pack_rows(build_pack_rows(item_doc))
    wc = []
    if wc_meta_value:
        try:
            parsed = json.loads(wc_meta_value) if isinstance(wc_meta_value, str) else wc_meta_value
            wc = _normalise_pack_rows(parsed)
        except Exception:
            wc = None
    return (wc is not None and erp == wc), _pack_rows_text(erp), _pack_rows_text(wc)

    
def expand_years(text: str):
    results = []
    text = text.replace("–", "-").replace("—", "-")

    def normalize(year: str, base=None):
        year = year.strip()
        if len(year) == 2:
            if base and len(base) == 4:
                century = base[:2]
            else:
                century = "20"
            year = century + year
        return year

    parts = re.split(r"[,\s]+", text.strip())

    for part in parts:
        if not part:
            continue

        if "-" in part:
            start, end = part.split("-")
            start = normalize(start)
            end = normalize(end, base=start)
            for y in range(int(start), int(end) + 1):
                results.append(str(y))
        else:
            results.append(normalize(part))

    results = sorted(set(results), key=int)
    return results


CHUNK_SIZE = 10
_current_batch_id = ""

@frappe.whitelist()
def bulk_run_item_sync(items):

    if isinstance(items, str):
        import json
        items = json.loads(items)

    user = frappe.session.user

    # ✅ Clean up stale batch records before starting new sync
    old_records = frappe.get_all(
        "DefaultValue",
        filters={"defkey": ["like", f"wc_bulk_sync_{user}%"], "parent": "__default"},
        fields=["name"]
    )
    for r in old_records:
        frappe.db.delete("DefaultValue", {"name": r.name})
    if old_records:
        frappe.db.commit()

    total_items = len(items)

    chunks = [
        items[i:i + CHUNK_SIZE]
        for i in range(0, total_items, CHUNK_SIZE)
    ]

    import json as _json
    batch_id = "%s_%s" % (
        frappe.utils.now().replace(" ", "_").replace(":", "-"),
        frappe.generate_hash(length=6),
    )
    cache_key = f"wc_bulk_sync_{user}_{batch_id}"
    frappe.db.set_default(
        cache_key,
        _json.dumps({
            "batch_id": batch_id,
            "chunks": chunks,
            "total_chunks": len(chunks),
            "completed_chunks": 0,
            "total_items": total_items,
            "synced_items": 0,
        }),
        parent="__default"
    )
    frappe.db.set_default(f"wc_bulk_sync_current_{user}", batch_id, parent="__default")
    frappe.db.commit()

    frappe.log_error(
        "Bulk Sync Started",
        f"Started bulk sync with {total_items} items in {len(chunks)} chunks — triggered by {user} — batch {batch_id}"
    )

    enqueue_next_chunk(user, batch_id)

    return {
        "status": "started",
        "batch_id": batch_id,
        "message": f"Sync started for {total_items} item(s)."
    }
    
def enqueue_next_chunk(user, batch_id=None):

    import json as _json
    if not batch_id:
        batch_id = frappe.db.get_default(f"wc_bulk_sync_current_{user}", parent="__default")
    if not batch_id:
        return
    cache_key = f"wc_bulk_sync_{user}_{batch_id}"
    raw = frappe.db.get_default(cache_key, parent="__default")
    progress = _json.loads(raw) if raw and raw.strip() else None

    if not progress:
        return

    completed = progress["completed_chunks"]
    chunks = progress["chunks"]

    if completed >= len(chunks):
        return

    running_jobs = []

    # check if RQ Job table exists before querying
    if frappe.db.table_exists("RQ Job"):
        running_jobs = frappe.get_all(
            "RQ Job",
            filters={
                "job_name": ["like", f"wc_sync_chunk_%_{batch_id}"],
                "status": ["in", ["queued", "started"]],
                "creation": [">", frappe.utils.add_to_date(None, minutes=-30)],
            },
            fields=["name", "job_name", "status", "creation", "queue"],
        )

    if running_jobs:
        frappe.enqueue(
            "woocommerce_fusion.tasks.sync_items.enqueue_next_chunk",
            user=user,
            queue="short",
            timeout=300,
            enqueue_after_commit=True,
            now=False,
            job_name=f"wc_sync_wait_{frappe.generate_hash()}",
        )
        return

    chunk = chunks[completed]

    frappe.enqueue(
        "woocommerce_fusion.tasks.sync_items.background_bulk_sync_chunk",
        items=chunk,
        chunk_index=completed,
        user=user,
        batch_id=batch_id,
        queue="long",
        timeout=18000,
        job_name=f"wc_sync_chunk_{completed}_{batch_id}",
    )
def background_bulk_sync_chunk(items, chunk_index, user=None, batch_id=None):

    frappe.set_user(user or "Administrator")
    frappe.local.wc_batch_id = batch_id or ""
    frappe.cache().set_value(f"wc_current_batch_{user}", batch_id or "", expires_in_sec=86400)


    synced_in_chunk = 0
    for item_code in items:
        try:
            if batch_id:
                frappe.cache().set_value(f"wc_batch_{item_code}", batch_id, expires_in_sec=3600)
            run_item_sync(item_code=item_code, enqueue=False)
            synced_in_chunk += 1
            if batch_id:
                frappe.db.sql("""
                    UPDATE `tabWoo Sync Log`
                    SET batch_id = %s
                    WHERE item_code = %s
                    AND (batch_id IS NULL OR batch_id = '')
                    AND creation >= NOW() - INTERVAL 2 MINUTE
                    ORDER BY creation DESC
                    LIMIT 1
                """, (batch_id, item_code))
                frappe.db.commit()
        except Exception:
            frappe.log_error(frappe.get_traceback(), "WooCommerce Sync Error")

    # always update progress regardless of errors
    
    try:
        import json as _json
        if not batch_id:
            result = frappe.db.sql("""
                SELECT defvalue FROM `tabDefaultValue`
                WHERE defkey = %s AND parent = '__default' LIMIT 1
            """, f"wc_bulk_sync_current_{user}", as_dict=True)
            batch_id = result[0].defvalue if result else None
        cache_key = f"wc_bulk_sync_{user}_{batch_id}"
        result = frappe.db.sql("""
            SELECT defvalue FROM `tabDefaultValue`
            WHERE defkey = %s AND parent = '__default' LIMIT 1
        """, cache_key, as_dict=True)
        raw = result[0].defvalue if result else None
        progress = _json.loads(raw) if raw and raw.strip() else None

        if progress:
            progress["completed_chunks"] += 1
            progress["synced_items"] = progress.get("synced_items", 0) + synced_in_chunk
            frappe.db.set_default(cache_key, _json.dumps(progress), parent="__default")
            frappe.db.commit()

            total_items = progress.get("total_items", "?")

            if progress["completed_chunks"] == progress["total_chunks"]:
                frappe.log_error(
                    "Bulk Sync Finished",
                    f"Finished bulk sync — batch {batch_id} — successfully processed all {total_items} items"
                )
                frappe.publish_realtime(
                    event="wc_bulk_sync_complete",
                    message={"status": "done"},
                    user=user
                )
                # Mark as finished — keep the record
                progress["status"] = "finished"
                frappe.db.set_default(cache_key, _json.dumps(progress), parent="__default")
                frappe.db.commit()
            else:
                enqueue_next_chunk(user, batch_id)
        else:
            frappe.log_error(
                "Bulk Sync Stopped Midway",
                f"Stopped bulk sync midway — batch {batch_id} — chunk {chunk_index}. "
                f"Items in this chunk: {len(items)}, chunk synced: {synced_in_chunk}"
            )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Bulk sync progress update failed")



@frappe.whitelist()
def verify_woo_match(log_name):
    log = frappe.get_doc("Woo Sync Log", log_name)
    item_code = log.item_code
    product_id = log.woocommerce_id

    sync = SynchroniseItem()
    resp = sync.wcapi.get(f"products/{product_id}")
    wc = resp.json()

    item = frappe.get_doc("Item", item_code)

    price_doc = frappe.get_all(
        "Item Price",
        filters={"item_code": item_code, "price_list": "Standard Selling"},
        fields=["price_list_rate"], limit=1
    )
    erp_price = price_doc[0].price_list_rate if price_doc else 0.0

    erp_stock = get_erp_stock_total(item_code)

    def get_wc_meta(key):
        for m in wc.get("meta_data", []):
            if m.get("key") == key:
                return m.get("value")
        return None

    results = {}

    # SKU
    results["SKU"] = {"match": wc.get("sku", "").strip() == item_code.strip()}

    # Price
    wc_price = float(wc.get("regular_price") or 0)
    results["Price"] = {"match": round(wc_price, 2) == round(float(erp_price), 2)}

    # Stock Quantity
    wc_stock = int(wc.get("stock_quantity") or 0)
    results["Stock Quantity"] = {"match": wc_stock == erp_stock}

    # Stock Status
    expected_status = "instock" if erp_stock > 0 else "onbackorder"
    results["Stock Status"] = {"match": wc.get("stock_status") == expected_status}

    # Product Name
    erp_name = re.sub(r"_x000[dD]_", "", item.custom_woo_name__arabic or item.item_name or "").strip()
    results["Product Name"] = {"match": wc.get("name", "").strip() == erp_name}

    # Arabic Name from WC meta
    wc_arabic = wc.get("name", "").strip()
    erp_arabic = (item.custom_woo_name__arabic or "").strip()
    results["Arabic Name"] = {"match": wc_arabic == erp_arabic}

    # Images
    wc_has_image = len(wc.get("images", [])) > 0
    erp_has_image = bool((item.custom_woo_image_url or "").strip())
    results["Images"] = {"match": wc_has_image == erp_has_image}

    # Pack options
    pack_match, pack_erp, pack_wc = compare_pack_options(item, get_wc_meta("adv_pack_options"))
    results["Pack Options"] = {"match": pack_match}

    # Compatibility
    sync2 = SynchroniseItem()
    compat_data, compat_count = sync2.build_compatibility_data(item_code)
    wc_compat_count_raw = get_wc_meta("add_compactable_details")
    wc_compat_count = int(wc_compat_count_raw) if wc_compat_count_raw else 0
    compat_match = (compat_count == wc_compat_count)

    if compat_match and compat_count > 0:
        for i in range(compat_count):
            erp_brand  = (compat_data.get(f"add_compactable_details_{i}_brand", "") or "").strip()
            erp_model  = (compat_data.get(f"add_compactable_details_{i}_model", "") or "").strip()
            erp_years  = (compat_data.get(f"add_compactable_details_{i}_years", "") or "").strip()
            erp_fuel   = (compat_data.get(f"add_compactable_details_{i}_variant", "") or "").strip()
            erp_engine = (compat_data.get(f"add_compactable_details_{i}_engine_size", "") or "").strip()
            wc_brand   = (get_wc_meta(f"add_compactable_details_{i}_brand") or "").strip()
            wc_model   = (get_wc_meta(f"add_compactable_details_{i}_model") or "").strip()
            wc_years   = (get_wc_meta(f"add_compactable_details_{i}_years") or "").strip()
            wc_fuel    = (get_wc_meta(f"add_compactable_details_{i}_variant") or "").strip()
            wc_engine  = (get_wc_meta(f"add_compactable_details_{i}_engine_size") or "").strip()
            if not all([
                erp_brand  == wc_brand,
                erp_model  == wc_model,
                erp_years  == wc_years,
                erp_fuel   == wc_fuel,
                erp_engine == wc_engine,
            ]):
                compat_match = False
                break

    results["Compatibility"] = {"match": compat_match}

    # Overall
    overall = all(v["match"] for v in results.values())

    # Save to log
    lines = []
    for k, v in results.items():
        icon = "✅" if v["match"] else "❌"
        if k == "Product Name":
            lines.append(f"{icon} Product Name\n    ERP: {erp_name}\n    WC:  {wc.get('name', '').strip()}")
        elif k == "Arabic Name":
            lines.append(f"{icon} Arabic Name\n    ERP: {erp_arabic}\n    WC:  {wc_arabic}")
        elif k == "Pack Options":
            lines.append(f"{icon} Pack Options\n    ERP: {pack_erp}\n    WC:  {pack_wc}")
        elif k == "Compatibility":
            lines.append(f"{icon} Compatibility\n    ERP: {compat_count} rows\n    WC:  {wc_compat_count} rows")
            if not compat_match and compat_count > 0:
                for i in range(compat_count):
                    erp_line = f"      Row {i+1} ERP: {compat_data.get(f'add_compactable_details_{i}_brand','')} | {compat_data.get(f'add_compactable_details_{i}_model','')} | {compat_data.get(f'add_compactable_details_{i}_years','')} | {compat_data.get(f'add_compactable_details_{i}_variant','')} | {compat_data.get(f'add_compactable_details_{i}_engine_size','')}"
                    wc_line  = f"      Row {i+1} WC:  {get_wc_meta(f'add_compactable_details_{i}_brand') or ''} | {get_wc_meta(f'add_compactable_details_{i}_model') or ''} | {get_wc_meta(f'add_compactable_details_{i}_years') or ''} | {get_wc_meta(f'add_compactable_details_{i}_variant') or ''} | {get_wc_meta(f'add_compactable_details_{i}_engine_size') or ''}"
                    lines.append(erp_line)
                    lines.append(wc_line)
        else:
            lines.append(f"{icon} {k}")

    frappe.db.set_value("Woo Sync Log", log_name, {
        "matching_confirmed": 1 if overall else 0,
        "last_verification": frappe.utils.now(),
        "verification_results": "\n".join(lines),
    })
    frappe.db.commit()

    return {"overall": overall, "fields": results}



@frappe.whitelist()
def verify_item_woo_match(item_code):
    iws = frappe.db.get_value(
        "Item WooCommerce Server",
        {"parent": item_code},
        ["woocommerce_id", "woocommerce_server"],
        as_dict=True
    )
    if not iws or not iws.woocommerce_id:
        frappe.get_doc({
            "doctype": "Woo Sync Log",
            "item_code": item_code,
            "item_name": frappe.db.get_value("Item", item_code, "item_name"),
            "sync_date": frappe.utils.nowdate(),
            "sync_time": frappe.utils.nowtime(),
            "status": "Skipped",
            "skip_reason": "No WooCommerce ID found for this item",
            "sync_trigger": "Verify",
        }).insert(ignore_permissions=True)
        frappe.db.commit()
        return {}

    sync = SynchroniseItem()
    resp = sync.wcapi.get(f"products/{iws.woocommerce_id}")
    wc = resp.json()

    item = frappe.get_doc("Item", item_code)

    price_doc = frappe.get_all(
        "Item Price",
        filters={"item_code": item_code, "price_list": "Standard Selling"},
        fields=["price_list_rate"], limit=1
    )
    erp_price = price_doc[0].price_list_rate if price_doc else 0.0

    erp_stock = get_erp_stock_total(item_code)

    def get_wc_meta(key):
        for m in wc.get("meta_data", []):
            if m.get("key") == key:
                return m.get("value")
        return None

    results = {}
    wc_price = float(wc.get("regular_price") or 0)
    wc_stock = int(wc.get("stock_quantity") or 0)
    erp_name = re.sub(r"_x000[dD]_", "", item.custom_woo_name__arabic or item.item_name or "").strip()
    wc_arabic = wc.get("name", "").strip()
    erp_arabic = re.sub(r"_x000[dD]_", "", item.custom_woo_name__arabic or "").strip()
    expected_status = "instock" if erp_stock > 0 else "onbackorder"

    results["SKU"] = {
        "match": wc.get("sku", "").strip() == item_code.strip(),
        "erp": item_code, "wc": wc.get("sku", "")
    }
    results["Price"] = {
        "match": round(wc_price, 2) == round(float(erp_price), 2),
        "erp": round(float(erp_price), 2), "wc": round(wc_price, 2)
    }
    results["Stock Quantity"] = {
        "match": wc_stock == erp_stock,
        "erp": erp_stock, "wc": wc_stock
    }
    results["Stock Status"] = {
        "match": wc.get("stock_status") == expected_status,
        "erp": expected_status, "wc": wc.get("stock_status")
    }
    results["Product Name"] = {
        "match": wc.get("name", "").strip() == erp_name,
        "erp": erp_name, "wc": wc.get("name", "").strip()
    }
    results["Arabic Name"] = {
        "match": wc_arabic == erp_arabic,
        "erp": erp_arabic, "wc": wc_arabic
    }
    results["Images"] = {
        "match": (len(wc.get("images", [])) > 0) == bool((item.custom_woo_image_url or "").strip()),
        "erp": "Has image" if item.custom_woo_image_url else "No image",
        "wc": "Has image" if wc.get("images") else "No image"
    }

    # Pack options
    pack_match, pack_erp, pack_wc = compare_pack_options(item, get_wc_meta("adv_pack_options"))
    results["Pack Options"] = {"match": pack_match, "erp": pack_erp, "wc": pack_wc}

    # Compatibility
    sync2 = SynchroniseItem()
    compat_data, compat_count = sync2.build_compatibility_data(item_code)
    wc_compat_count_raw = get_wc_meta("add_compactable_details")
    wc_compat_count = int(wc_compat_count_raw) if wc_compat_count_raw else 0
    compat_match = (compat_count == wc_compat_count)

    if compat_match and compat_count > 0:
        for i in range(compat_count):
            if not all([
                (compat_data.get(f"add_compactable_details_{i}_brand", "") or "").strip() == (get_wc_meta(f"add_compactable_details_{i}_brand") or "").strip(),
                (compat_data.get(f"add_compactable_details_{i}_model", "") or "").strip() == (get_wc_meta(f"add_compactable_details_{i}_model") or "").strip(),
                (compat_data.get(f"add_compactable_details_{i}_years", "") or "").strip() == (get_wc_meta(f"add_compactable_details_{i}_years") or "").strip(),
                (compat_data.get(f"add_compactable_details_{i}_variant", "") or "").strip() == (get_wc_meta(f"add_compactable_details_{i}_variant") or "").strip(),
                (compat_data.get(f"add_compactable_details_{i}_engine_size", "") or "").strip() == (get_wc_meta(f"add_compactable_details_{i}_engine_size") or "").strip(),
            ]):
                compat_match = False
                break

    results["Compatibility"] = {
        "match": compat_match,
        "erp": f"{compat_count} rows",
        "wc": f"{wc_compat_count} rows"
    }

    # Categories: website categories must equal the stored Woo IDs of the item's
    # Sub Category and its Main Category (read-only, never creates anything)
    _, woo_f_cat = sync._cat_fields("Category")
    _, woo_f_sub = sync._cat_fields("Sub Category")
    main_name = item.category
    if item.sub_category:
        main_name = frappe.db.get_value("Sub Category", item.sub_category, "custom_main_category") or main_name
    expected = set()
    for dt, name, f in (("Category", main_name, woo_f_cat), ("Sub Category", item.sub_category, woo_f_sub)):
        if name and f:
            v = frappe.db.get_value(dt, name, f)
            if v and str(v).strip().isdigit():
                expected.add(int(v))
    wc_cats = wc.get("categories", []) or []
    results["Categories"] = {
        "match": bool(expected) and expected == {c.get("id") for c in wc_cats},
        "erp": ", ".join(str(i) for i in sorted(expected)) or "not mapped yet",
        "wc": ", ".join(f"{c.get('id')} {c.get('name')}" for c in wc_cats) or "none",
    }

    overall = all(v["match"] for v in results.values())
    overall_ignore_stock = all(
        v["match"] for k, v in results.items()
        if k not in ("Stock Quantity", "Stock Status")
    )
    stock_mismatch = (
        not results.get("Stock Quantity", {}).get("match", True) or
        not results.get("Stock Status", {}).get("match", True)
    )
    return {
        "overall": overall,
        "overall_ignore_stock": overall_ignore_stock,
        "stock_mismatch": stock_mismatch,
        "fields": results
    }


@frappe.whitelist()
def verify_item_woo_match_and_log(item_code):
    result = verify_item_woo_match(item_code)
    if not result:
        return

    fields = result.get("fields", {})
    overall = result.get("overall", False)

    iws = frappe.db.get_value(
        "Item WooCommerce Server",
        {"parent": item_code},
        "woocommerce_id"
    )

    lines = []
    lines.append("✅ All fields match" if overall else "❌ Mismatches found")
    lines.append("-" * 50)
    for k, v in fields.items():
        icon = "✅" if v.get("match") else "❌"
        erp = v.get("erp", "")
        wc  = v.get("wc", "")
        lines.append(f"{icon} {k}")
        lines.append(f"    ERP: {erp}")
        lines.append(f"    WC:  {wc}")
        lines.append("")

    frappe.get_doc({
        "doctype": "Woo Verification Log",
        "item_code": item_code,
        "item_name": frappe.db.get_value("Item", item_code, "item_name"),
        "woocommerce_id": iws or "",
        "verification_date": frappe.utils.nowdate(),
        "verification_time": frappe.utils.nowtime(),
        "overall_status": "✅ Match" if overall else ("⚠️ Stock Only" if result.get("overall_ignore_stock") else "❌ Mismatch"),
        "verified": 1 if result.get("overall_ignore_stock") else 0,
        "stock_mismatch": 1 if result.get("stock_mismatch") else 0,
        "result": "\n".join(lines),
    }).insert(ignore_permissions=True)
    frappe.db.commit()

    return result
    