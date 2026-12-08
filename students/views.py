from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone

from students.models import Student
from rooms.models import RoomPricing, Bed, RoomCategory
from hostels.models import Hostel, Announcement
from exchanges.models import ExchangeRequest, ExchangeProposal, ProposalParticipant, PolicyRule
from exchanges.services import create_direct_proposal, validate_student_eligibility
from finance.models import StudentAccount
from notifications.models import Notification

@login_required
def student_dashboard(request):
    user = request.user
    student = getattr(user, 'student_profile', None)
    if not student:
        messages.error(request, "Student profile not found for this user account.")
        return redirect('user_profile')

    # Current Room Pricing
    annual_fee = None
    if student.current_bed and student.current_room and student.current_hostel:
        pricing = RoomPricing.objects.filter(
            hostel=student.current_hostel,
            category=student.current_room.category,
            is_active=True
        ).first()
        if pricing:
            annual_fee = pricing.annual_fee

    # Student Account
    account, _ = StudentAccount.objects.get_or_create(student=student)

    # Active Requests & Recent Request History
    active_requests = ExchangeRequest.objects.filter(student=student).exclude(
        status__in=['COMPLETED', 'CANCELLED', 'EXPIRED']
    ).prefetch_related('preferred_hostels', 'preferred_categories')
    all_requests = ExchangeRequest.objects.filter(student=student).prefetch_related(
        'preferred_hostels', 'preferred_categories'
    ).order_by('-created_at')[:10]

    # Proposals involving this student
    participations = list(
        ProposalParticipant.objects.filter(student=student)
        .select_related('proposal', 'from_bed', 'to_bed', 'to_bed__room', 'to_bed__room__hostel')
        .prefetch_related('proposal__participants', 'proposal__participants__student')
        .order_by('-proposal__created_at')
    )
    pending_my_acceptance = [
        p for p in participations
        if p.status == 'PENDING' and p.proposal.status == 'PROPOSED' and not p.proposal.is_expired
    ]
    active_proposals = [
        p for p in participations
        if p.proposal.status in ['PROPOSED', 'ACCEPTED_BY_ALL', 'PENDING_WARDEN_APPROVAL', 'APPROVED_BY_WARDENS', 'PAYMENT_PENDING']
        and not p.proposal.is_expired
    ]
    matched_proposal = active_proposals[0].proposal if active_proposals else None

    # Transfer Records
    transfer_records = student.transfer_records.select_related(
        'previous_hostel', 'previous_room', 'previous_bed',
        'new_hostel', 'new_room', 'new_bed'
    ).order_by('-transfer_date')

    # Announcements
    announcements = Announcement.objects.filter(
        is_active=True
    ).filter(
        target_hostel__in=[student.current_hostel, None]
    )[:5]

    # Warden / Admin Messages (notifications of type ANNOUNCEMENT sent to this student)
    warden_messages = Notification.objects.filter(
        recipient=user,
        notification_type='ANNOUNCEMENT'
    ).order_by('-created_at')[:8]

    # Eligibility Check
    is_eligible, eligibility_msg = validate_student_eligibility(student)

    context = {
        'student': student,
        'annual_fee': annual_fee,
        'account': account,
        'active_requests': active_requests,
        'all_requests': all_requests,
        'participations': participations,
        'pending_my_acceptance': pending_my_acceptance,
        'active_proposals': active_proposals,
        'matched_proposal': matched_proposal,
        'transfer_records': transfer_records,
        'announcements': announcements,
        'warden_messages': warden_messages,
        'is_eligible': is_eligible,
        'eligibility_msg': eligibility_msg,
    }
    return render(request, 'dashboards/student_dashboard.html', context)

@login_required
def create_exchange_request(request):
    user = request.user
    student = getattr(user, 'student_profile', None)
    if not student:
        messages.error(request, "Only students can submit exchange requests.")
        return redirect('dashboard_redirect')

    policy = PolicyRule.get_current()
    is_eligible, reason = validate_student_eligibility(student, policy)
    if not is_eligible:
        messages.error(request, f"Eligibility validation failed: {reason}")
        return redirect('student_dashboard')

    existing_active = ExchangeRequest.objects.filter(student=student, status='ACTIVE').first()
    if existing_active:
        messages.warning(
            request,
            f"You already have an active exchange request (#{existing_active.id}). Cancel it first if you want to submit updated preferences."
        )
        return redirect('student_dashboard')

    if request.method == 'POST':
        preferred_hostel_ids = request.POST.getlist('preferred_hostels')
        preferred_cat_ids = request.POST.getlist('preferred_categories')
        preferred_floor = request.POST.get('preferred_floor')
        reason_text = request.POST.get('reason', '')
        target_bed_id = request.POST.get('specific_target_bed')

        req_obj = ExchangeRequest.objects.create(
            student=student,
            current_bed=student.current_bed,
            preferred_floor=int(preferred_floor) if preferred_floor and preferred_floor.isdigit() else None,
            specific_target_bed_id=int(target_bed_id) if target_bed_id and target_bed_id.isdigit() else None,
            reason=reason_text,
            status='ACTIVE'
        )

        if preferred_hostel_ids:
            req_obj.preferred_hostels.set(preferred_hostel_ids)
        if preferred_cat_ids:
            req_obj.preferred_categories.set(preferred_cat_ids)

        messages.success(request, f"Exchange request #{req_obj.id} submitted successfully! Our matching engine will monitor candidate beds.")
        return redirect('student_dashboard')

    # Same gender hostels only!
    eligible_hostels = Hostel.objects.filter(gender=student.gender)
    all_categories = RoomCategory.objects.all()

    context = {
        'student': student,
        'hostels': eligible_hostels,
        'categories': all_categories,
        'policy': policy,
    }
    return render(request, 'exchanges/create_request.html', context)

@login_required
def propose_direct_exchange(request):
    user = request.user
    student = getattr(user, 'student_profile', None)
    if not student:
        messages.error(request, "Only students can propose exchanges.")
        return redirect('dashboard_redirect')

    policy = PolicyRule.get_current()
    is_eligible, reason = validate_student_eligibility(student, policy)
    if not is_eligible:
        messages.error(request, f"Eligibility validation failed: {reason}")
        return redirect('student_dashboard')

    if request.method == 'POST':
        target_student_id = request.POST.get('target_student_id')
        remarks = request.POST.get('remarks', '')

        if not target_student_id:
            messages.error(request, "Please select an exchange partner.")
            return redirect('propose_direct_exchange')

        target_student = get_object_or_404(Student, id=target_student_id)

        proposal, msg = create_direct_proposal(student, target_student, remarks=remarks)
        if proposal:
            messages.success(request, f"Direct exchange proposal {proposal.proposal_code} created successfully! Awaiting peer acceptance.")
            return redirect('proposal_detail', proposal_id=proposal.id)
        else:
            messages.error(request, f"Could not create proposal: {msg}")

    # Eligible partners list (Same gender, currently allocated, active, exclude self & busy students)
    busy_student_ids = ProposalParticipant.objects.filter(
        proposal__status__in=['PROPOSED', 'ACCEPTED_BY_ALL', 'PENDING_WARDEN_APPROVAL', 'PAYMENT_PENDING']
    ).values_list('student_id', flat=True)

    candidate_qs = Student.objects.filter(
        gender=student.gender,
        account_status='ACTIVE',
        disciplinary_status__in=['CLEAN', 'WARNING'],
        fee_status__in=['PAID', 'PARTIAL'],
        current_bed__isnull=False
    ).exclude(id=student.id).exclude(id__in=busy_student_ids)

    if not policy.allow_cross_hostel:
        candidate_qs = candidate_qs.filter(current_hostel=student.current_hostel)
    if not policy.allow_cross_category and student.current_room:
        candidate_qs = candidate_qs.filter(current_room__category=student.current_room.category)
    if not policy.allow_cross_academic_year:
        candidate_qs = candidate_qs.filter(academic_year=student.academic_year)
    if not policy.allow_cross_course:
        candidate_qs = candidate_qs.filter(course=student.course)

    candidate_students = candidate_qs.select_related(
        'user', 'current_hostel', 'current_room', 'current_bed', 'current_room__category'
    ).order_by('id')

    target_param = request.GET.get('target')
    selected_target_id = int(target_param) if target_param and target_param.isdigit() else None
    selected_target = candidate_students.filter(id=selected_target_id).first() if selected_target_id else None

    context = {
        'student': student,
        'candidates': candidate_students,
        'policy': policy,
        'selected_target_id': selected_target_id,
        'selected_target': selected_target,
    }
    return render(request, 'exchanges/propose_direct.html', context)


@login_required
def cancel_exchange_request(request, request_id):
    student = getattr(request.user, 'student_profile', None)
    if not student:
        messages.error(request, "Only students can cancel exchange requests.")
        return redirect('dashboard_redirect')

    req_obj = get_object_or_404(ExchangeRequest, id=request_id, student=student)
    if request.method == 'POST':
        if req_obj.status == 'ACTIVE':
            req_obj.status = 'CANCELLED'
            req_obj.save(update_fields=['status'])
            messages.info(request, f"Exchange request #{req_obj.id} has been cancelled.")
        else:
            messages.warning(request, f"Request #{req_obj.id} cannot be cancelled in its current state ({req_obj.get_status_display()}).")
    return redirect('student_dashboard')
