from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .db import get_db
from .errors import ValidationFailed
from .serializers import AddItemSerializer, CheckoutSerializer, SetQuantitySerializer
from .services import carts, checkout, coupons, reports
from .services.serialize import present_coupon, present_order, present_product


def _validated(serializer_cls, data):
    serializer = serializer_cls(data=data)
    if not serializer.is_valid():
        raise ValidationFailed("Invalid request body.", serializer.errors)
    return serializer.validated_data


class ProductList(APIView):
    def get(self, request):
        products = get_db().products.find().sort("_id", 1)
        return Response({"products": [present_product(p) for p in products]})


class CartCollection(APIView):
    def post(self, request):
        cart = carts.create_cart()
        return Response(carts.present_cart(cart), status=status.HTTP_201_CREATED)


class CartDetail(APIView):
    def get(self, request, cart_id):
        return Response(carts.present_cart(carts.load_cart(cart_id)))


class CartItems(APIView):
    def post(self, request, cart_id):
        data = _validated(AddItemSerializer, request.data)
        cart = carts.add_item(cart_id, data["product_id"], data["quantity"])
        return Response(carts.present_cart(cart))


class CartItemDetail(APIView):
    def put(self, request, cart_id, product_id):
        data = _validated(SetQuantitySerializer, request.data)
        cart = carts.set_item_quantity(cart_id, product_id, data["quantity"])
        return Response(carts.present_cart(cart))

    def delete(self, request, cart_id, product_id):
        return Response(carts.present_cart(carts.remove_item(cart_id, product_id)))


class CartCheckout(APIView):
    def post(self, request, cart_id):
        data = _validated(CheckoutSerializer, request.data or {})
        order, created = checkout.checkout(cart_id, data.get("coupon_code"))
        response = Response(present_order(order),
                            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
        response["Idempotent-Replayed"] = "false" if created else "true"
        return response


class OrderDetail(APIView):
    def get(self, request, order_id):
        return Response(present_order(checkout.get_order(order_id)))


# ---- Administrative operations (no auth implemented; everything under /api/admin/) ----

class AdminCouponGenerate(APIView):
    def post(self, request):
        return Response(present_coupon(coupons.generate_coupon()), status=status.HTTP_201_CREATED)


class AdminCouponList(APIView):
    def get(self, request):
        return Response({"coupons": [present_coupon(c) for c in coupons.list_coupons()]})


class AdminReport(APIView):
    def get(self, request):
        return Response(reports.sales_summary())
