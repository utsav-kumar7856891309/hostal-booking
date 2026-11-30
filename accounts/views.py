from decimal import Decimal
from django.shortcuts import render, redirect
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.contrib import messages
from django.db import transaction, models
from django.utils import timezone

from accounts.models import User
from students.models import Student
from finance.models import StudentAccount
from audit.models import AuditEntry

DAY_SCHOLAR_LOGIN_MSG = "The hostel booking slot is not for the day-scholar."


def _resolve_user_by_login_id(login_id):
    """Resolve a User from username, registration number, student ID, or email."""
    user = User.objects.filter(username__iexact=login_id).first()
    if user:
        return user

    student = Student.objects.filter(
        models.Q(registration_number__iexact=login_id) |
        models.Q(student_id__iexact=login_id) |
        models.Q(email__iexact=login_id)
    ).select_related('user').first()
    if student and student.user:
        return student.user

    return User.objects.filter(email__iexact=login_id).first()


def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard_redirect')

    if request.method == 'POST':
        login_id = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        portal = request.POST.get('portal', 'hostel_booking')

        if not login_id or not password:
            messages.error(request, "Please enter your User ID / Registration Number and Password.")
            return render(request, 'accounts/login.html')

        resolved_user = _resolve_user_by_login_id(login_id)
        target_username = resolved_user.username if resolved_user else login_id

        user = authenticate(request, username=target_username, password=password)

        if user is not None:
            if not user.is_active:
                messages.error(request, "This account is inactive. Please contact the University Administration.")
                return render(request, 'accounts/login.html')

            if user.is_student:
                student = getattr(user, 'student_profile', None)
                if not student or student.is_day_scholar:
                    messages.warning(request, DAY_SCHOLAR_LOGIN_MSG)
                    return render(request, 'accounts/login.html')

                login(request, user)
                if portal == 'fee_accounts':
                    return redirect('my_financial_account')
                return redirect('student_dashboard')
            else:
                login(request, user)
                return redirect('dashboard_redirect')
        else:
            messages.error(request, "Invalid User ID / Registration Number or Password. Please re-check or use quick demo fill.")
            return render(request, 'accounts/login.html')

    return render(request, 'accounts/login.html')


def forgot_password_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard_redirect')

    if request.method == 'POST':
        login_id = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')
        context = {'prefill_username': login_id, 'prefill_email': email}

        if not login_id or not email or not new_password or not confirm_password:
            messages.error(request, "All fields are required to reset your password.")
            return render(request, 'accounts/forgot_password.html', context)

        if new_password != confirm_password:
            messages.error(request, "New password and confirmation password do not match.")
            return render(request, 'accounts/forgot_password.html', context)

        user = _resolve_user_by_login_id(login_id)
        student = getattr(user, 'student_profile', None) if user else None
        email_matches = bool(
            user and (
                (user.email and user.email.lower() == email.lower()) or
                (student and student.email and student.email.lower() == email.lower())
            )
        )

        if not user or not user.is_active or not email_matches:
            messages.error(request, "No active account matched the provided User ID / Registration Number and Email.")
            return render(request, 'accounts/forgot_password.html', context)

        try:
            validate_password(new_password, user=user)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return render(request, 'accounts/forgot_password.html', context)

        user.set_password(new_password)
        user.save(update_fields=['password'])

        AuditEntry.objects.create(
            actor=user,
            action='PASSWORD_RESET',
            entity_type='User',
            entity_id=str(user.id),
            description=f"Password reset completed via Forgot Password for user {user.username}."
        )

        messages.success(request, "Password reset successfully! Please log in with your new password.")
        return redirect('login')

    return render(request, 'accounts/forgot_password.html')

def register_view(request):
    """
    Allows a new student without an account to register directly on HostelX.
    Creates User, Student (student_type='HOSTEL'), and StudentAccount, then
    redirects to the room booking catalog.
    """
    if request.user.is_authenticated:
        return redirect('dashboard_redirect')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        gender = request.POST.get('gender', 'Male')
        course = request.POST.get('course', 'B.Tech Computer Science')
        department = request.POST.get('department', 'Computer Science & Engineering').strip()
        academic_year = request.POST.get('academic_year', '1st Year')
        admission_year = request.POST.get('admission_year', '2026').strip()
        context = {'form_data': request.POST}

        if not username or not email or not password or not first_name or not phone:
            messages.error(request, "Please fill in all required registration fields.")
            return render(request, 'accounts/register.html', context)

        if password != confirm_password:
            messages.error(request, "Passwords do not match.")
            return render(request, 'accounts/register.html', context)

        try:
            validate_password(password)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return render(request, 'accounts/register.html', context)

        if User.objects.filter(username__iexact=username).exists():
            messages.error(request, f"Username '{username}' is already taken. Please choose another.")
            return render(request, 'accounts/register.html', context)

        if User.objects.filter(email__iexact=email).exists() or Student.objects.filter(email__iexact=email).exists():
            messages.error(request, f"Email '{email}' is already registered.")
            return render(request, 'accounts/register.html', context)

        if gender not in ('Male', 'Female'):
            gender = 'Male'

        try:
            adm_year_int = int(admission_year) if admission_year else 2026
        except ValueError:
            adm_year_int = 2026

        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                role=User.Role.STUDENT,
                phone_number=phone,
            )

            base_code = ''.join(ch for ch in username.upper() if ch.isalnum() or ch == '_')[:18] or str(user.id)
            stu_id = f"STU2026_{base_code}"
            reg_no = f"REG2026_{base_code}"
            if Student.objects.filter(models.Q(student_id=stu_id) | models.Q(registration_number=reg_no)).exists():
                stu_id = f"STU2026_{user.id}"
                reg_no = f"REG2026_{user.id}"

            student = Student.objects.create(
                user=user,
                student_id=stu_id,
                registration_number=reg_no,
                full_name=f"{first_name} {last_name}".strip() or username,
                email=email,
                mobile_number=phone,
                gender=gender,
                student_type='HOSTEL',
                course=course,
                department=department or 'Engineering',
                academic_year=academic_year,
                admission_year=adm_year_int,
                fee_status='PAID',
                disciplinary_status='CLEAN',
                account_status='ACTIVE',
            )

            StudentAccount.objects.create(
                student=student,
                balance=Decimal('0.00'),
                outstanding_due=Decimal('0.00'),
            )

            AuditEntry.objects.create(
                actor=user,
                action='STUDENT_REGISTRATION',
                entity_type='Student',
                entity_id=str(student.id),
                description=f"New student {student.full_name} ({student.student_id}) registered directly."
            )

            login(request, user)
            messages.success(
                request,
                f"Account created successfully! Welcome to HostelX, {student.full_name}. You can now book your hostel room."
            )
            return redirect('room_booking_catalog')

    return render(request, 'accounts/register.html')

def logout_view(request):
    logout(request)
    messages.info(request, "You have been logged out successfully.")
    return redirect('login')

@login_required
def dashboard_redirect(request):
    """
    Directs the user to their designated role dashboard.
    """
    user = request.user
    if user.is_student:
        return redirect('student_dashboard')
    elif user.is_warden:
        return redirect('warden_dashboard')
    elif user.is_chief_warden:
        return redirect('chief_warden_dashboard')
    elif user.is_admin_user:
        return redirect('admin_dashboard')
    elif user.is_dean:
        return redirect('dean_dashboard')
    else:
        return redirect('user_profile')

@login_required
def user_profile(request):
    return render(request, 'accounts/profile.html')
