from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    ShopSettingsViewSet,
    PartyViewSet,
    CustomerSiteViewSet,
    CategoryViewSet,
    ProductViewSet,
    BankViewSet,
    TransactionViewSet,
    ExpenseCategoryViewSet,
    ExpenseViewSet,
    HawlatViewSet,
    InvoiceEditLogViewSet,
    DashboardStatsView,
    LoginView,
    MeView,
    LogoutView,
    UserManagementViewSet,
    BackupTriggerView,
    BackupStatusView,
    PortalMeView,
    PortalWithdrawRequestView,
)

router = DefaultRouter()
router.register(r'settings', ShopSettingsViewSet, basename='settings')
router.register(r'parties', PartyViewSet, basename='party')
router.register(r'customer-sites', CustomerSiteViewSet, basename='customer-site')
router.register(r'categories', CategoryViewSet, basename='category')
router.register(r'products', ProductViewSet, basename='product')
router.register(r'banks', BankViewSet, basename='bank')
router.register(r'transactions', TransactionViewSet, basename='transaction')
router.register(r'expense-categories', ExpenseCategoryViewSet, basename='expense-category')
router.register(r'expenses', ExpenseViewSet, basename='expense')
router.register(r'hawlats', HawlatViewSet, basename='hawlat')
router.register(r'edit-logs', InvoiceEditLogViewSet, basename='edit-log')
router.register(r'auth/users', UserManagementViewSet, basename='auth-users')

urlpatterns = [
    path('auth/login/', LoginView.as_view(), name='auth-login'),
    path('auth/me/', MeView.as_view(), name='auth-me'),
    path('auth/logout/', LogoutView.as_view(), name='auth-logout'),
    path('portal/me/', PortalMeView.as_view(), name='portal-me'),
    path('portal/withdraw-requests/', PortalWithdrawRequestView.as_view(), name='portal-withdraw-requests'),
    path('portal/withdraw-requests/<int:pk>/', PortalWithdrawRequestView.as_view(), name='portal-withdraw-request-detail'),
    path('dashboard/stats/', DashboardStatsView.as_view(), name='dashboard-stats'),
    path('backup/trigger/', BackupTriggerView.as_view(), name='backup-trigger'),
    path('backup/status/', BackupStatusView.as_view(), name='backup-status'),
    path('', include(router.urls)),
]

