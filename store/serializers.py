"""Request-body validation only. Responses are built from service-layer dicts."""
from rest_framework import serializers

from .services.carts import MAX_LINE_QUANTITY


class StrictIntegerField(serializers.IntegerField):
    """Accept JSON integers only: reject "2", 2.0, 2.5 and true rather than coercing."""

    def to_internal_value(self, data):
        if isinstance(data, bool) or not isinstance(data, int):
            self.fail("invalid")
        return super().to_internal_value(data)



class AddItemSerializer(serializers.Serializer):
    product_id = serializers.CharField(max_length=64)
    quantity = StrictIntegerField(min_value=1, max_value=MAX_LINE_QUANTITY)


class SetQuantitySerializer(serializers.Serializer):
    quantity = StrictIntegerField(min_value=1, max_value=MAX_LINE_QUANTITY)


class CheckoutSerializer(serializers.Serializer):
    coupon_code = serializers.CharField(max_length=64, required=False, allow_null=True)
