from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied

def get_user_role(user):
    if not user or not user.is_authenticated:
        return 'anonymous'
    if user.is_superuser:
        return 'developer'
    if hasattr(user, 'profile') and user.profile and user.profile.role:
        return user.profile.role
    return 'viewer'

class RoleBasedAccessPermission(permissions.BasePermission):
    """
    4-Tier Role-Based Access Control:
    1. 'developer': Full unrestricted access (GET, POST, PUT, PATCH, DELETE) across all resources including invoice edit/delete.
    2. 'admin':
       - Full access across all modules (parties, products, expenses, banks, hawlats, settings, users, etc.).
       - Can create (POST), view (GET), and edit (PUT/PATCH) transactions/invoices.
       - STRICTLY FORBIDDEN from deleting (DELETE) transactions/invoices.
    3. 'manager':
       - Same operational access as 'admin' across all ERP modules (parties, products, expenses, banks, hawlats, transactions/invoices).
       - STRICTLY FORBIDDEN from deleting (DELETE) transactions/invoices.
       - STRICTLY FORBIDDEN from modifying shop/admin settings (only read-only GET on settings; own profile via /auth/me/ & biometric remain allowed).
       - No access to User Management or Backup endpoints (gated by IsAdminUserOnly).
    4. 'viewer':
       - Read-only access (SAFE_METHODS: GET, HEAD, OPTIONS) on all resources.
       - CANNOT create (POST), edit (PUT/PATCH), or delete (DELETE) anything (View Only).
    """
    message = 'আপনার এই কাজটি করার পর্যাপ্ত অনুমতি নেই।'

    def _is_settings_view(self, view):
        view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
        return 'setting' in str(view_name).lower()

    def _is_transaction_view(self, view):
        view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
        return 'transaction' in str(view_name).lower() or getattr(view, 'is_transaction_view', False)

    def has_permission(self, request, view):
        # Allow OPTIONS requests freely for CORS
        if request.method == 'OPTIONS':
            return True

        if not request.user or not request.user.is_authenticated:
            return False

        role = get_user_role(request.user)

        # 0. Portal roles (customer / engineer) are strictly blocked from all main ERP APIs
        if role in ('customer', 'engineer'):
            raise PermissionDenied('পোর্টাল অ্যাকাউন্ট থেকে মূল ERP ডেটা অ্যাক্সেস করার অনুমতি নেই।')

        # 1. Developer has unrestricted access
        if role == 'developer':
            return True

        # 2. Viewer is strictly read-only across the entire system
        if role in ('viewer', 'staff'):
            if request.method in permissions.SAFE_METHODS:
                return True
            raise PermissionDenied('ভিউয়ার হিসেবে আপনার কোনো তথ্য তৈরি, পরিবর্তন বা মুছে ফেলার অনুমতি নেই (শুধুমাত্র দেখার অনুমতি রয়েছে)।')

        # 3. Admin & Manager permissions
        if role in ('admin', 'manager'):
            if role == 'manager' and self._is_settings_view(view):
                if request.method in permissions.SAFE_METHODS:
                    return True
                raise PermissionDenied('ম্যানেজার হিসেবে সেটিংস পরিবর্তন করার অনুমতি নেই (শুধুমাত্র প্রোফাইল ও বায়োমেট্রিক অ্যাক্সেস রয়েছে)।')

            if self._is_transaction_view(view):
                # Admin & Manager CANNOT delete any invoice or transaction (Developer only)
                if request.method == 'DELETE':
                    raise PermissionDenied('ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।')

                # Admin & Manager CAN view (GET), create (POST), and edit (PUT/PATCH) invoices / transactions
                return True

            # For all other resources, Admin & Manager have full access
            return True

        return True

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False

        role = get_user_role(request.user)

        if role in ('customer', 'engineer'):
            raise PermissionDenied('পোর্টাল অ্যাকাউন্ট থেকে মূল ERP ডেটা অ্যাক্সেস করার অনুমতি নেই।')

        if role == 'developer':
            return True

        if role in ('viewer', 'staff'):
            if request.method in permissions.SAFE_METHODS:
                return True
            raise PermissionDenied('ভিউয়ার হিসেবে আপনার কোনো তথ্য পরিবর্তন বা মুছে ফেলার অনুমতি নেই।')

        if role in ('admin', 'manager'):
            if role == 'manager' and self._is_settings_view(view):
                if request.method in permissions.SAFE_METHODS:
                    return True
                raise PermissionDenied('ম্যানেজার হিসেবে সেটিংস পরিবর্তন করার অনুমতি নেই (শুধুমাত্র প্রোফাইল ও বায়োমেট্রিক অ্যাক্সেস রয়েছে)।')

            if self._is_transaction_view(view):
                if request.method == 'DELETE':
                    raise PermissionDenied('ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।')
                return True

            return True

        return True

class IsAdminUserOnly(permissions.BasePermission):
    """
    Permission class allowing only Admin and Developer users (e.g. for user management).
    """
    message = 'শুধুমাত্র অ্যাডমিন ও ডেভেলপার এই কাজটি করার অনুমতি প্রাপ্ত।'

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        role = get_user_role(request.user)
        return role in ['developer', 'admin'] or request.user.is_superuser
