from django.urls import path

from . import views

urlpatterns = [
    path("products", views.ProductList.as_view()),
    path("carts", views.CartCollection.as_view()),
    path("carts/<str:cart_id>", views.CartDetail.as_view()),
    path("carts/<str:cart_id>/items", views.CartItems.as_view()),
    path("carts/<str:cart_id>/items/<str:product_id>", views.CartItemDetail.as_view()),
    path("carts/<str:cart_id>/checkout", views.CartCheckout.as_view()),
    path("orders/<str:order_id>", views.OrderDetail.as_view()),
    path("admin/coupons", views.AdminCouponList.as_view()),
    path("admin/coupons/generate", views.AdminCouponGenerate.as_view()),
    path("admin/report", views.AdminReport.as_view()),
]
