-- Runs against a freshly seeded twin. All fixture changes are rolled back.
\ir queue.sql

begin;
set local role service_role;

do $$
declare
    original jsonb;
    rebooked jsonb;
    next_slot text;
    busy_slot text;
    patient text := 'PT-1002';
    first_request uuid := gen_random_uuid();
    committed jsonb;
begin
    if jsonb_array_length(public.sahay_twin_directory()->'doctors') <> 5 then
        raise exception 'Doctor fixture count mismatch';
    end if;
    if jsonb_array_length(public.sahay_twin_directory('CARD', 'kn-IN')->'doctors') <> 1 then
        raise exception 'Department and language filters did not apply';
    end if;

    begin
        perform public.sahay_twin_patient_summary(patient, 'reports');
        raise exception 'Report access was not refused';
    exception when insufficient_privilege then
        null;
    end;
    if jsonb_array_length(public.sahay_twin_patient_summary(patient, 'reports', true)->'items') <> 2 then
        raise exception 'Report lookup returned the wrong patient records';
    end if;

    original := public.sahay_twin_patient_summary(patient, 'visits')->'items'->0;
    begin
        perform public.sahay_twin_visit_action(
            'PT-1004', gen_random_uuid(), 'cancel', true,
            p_appointment => original->>'appointment_code', p_expected_version => 1
        );
        raise exception 'Cross-patient cancellation was not refused';
    exception when no_data_found then
        null;
    end;
    begin
        perform public.sahay_twin_visit_action(
            patient, gen_random_uuid(), 'cancel', false,
            p_appointment => original->>'appointment_code', p_expected_version => 1
        );
        raise exception 'Unconfirmed cancellation was not refused';
    exception when invalid_parameter_value then
        null;
    end;
    begin
        perform public.sahay_twin_visit_action(
            patient, gen_random_uuid(), 'cancel', true,
            p_appointment => original->>'appointment_code', p_expected_version => 99
        );
        raise exception 'Cancellation with a stale version was not refused';
    exception when invalid_parameter_value then
        null;
    end;

    next_slot := public.sahay_twin_availability(p_doctor => 'DR-103')->'slots'->0->>'slot_code';
    busy_slot := (
        select tally->>'slot_code'
          from jsonb_array_elements(public.sahay_twin_availability(p_doctor => 'DR-103')->'slots') tally
         where tally->>'slot_code' <> next_slot limit 1
    );
    committed := public.sahay_twin_visit_action('PT-1001', first_request, 'book', true, busy_slot);
    if committed is distinct from public.sahay_twin_visit_action('PT-1001', first_request, 'book', true, busy_slot) then
        raise exception 'Booking retry returned a different receipt';
    end if;
    begin
        perform public.sahay_twin_visit_action(
            patient, gen_random_uuid(), 'reschedule', true, busy_slot, original->>'appointment_code', 1
        );
        raise exception 'Taken slot was accepted';
    exception when unique_violation then
        null;
    end;
    if public.sahay_twin_patient_summary(patient, 'visits')->'items'->0 <> original then
        raise exception 'Failed reschedule changed the original appointment';
    end if;
    committed := public.sahay_twin_visit_action(
        patient, gen_random_uuid(), 'reschedule', true, next_slot, original->>'appointment_code', 1
    );
    if committed->>'version' is distinct from '2' or committed->>'slot_code' is distinct from next_slot then
        raise exception 'Reschedule did not commit the expected slot';
    end if;
    perform public.sahay_twin_visit_action(
        patient, gen_random_uuid(), 'cancel', true,
        p_appointment => original->>'appointment_code', p_expected_version => 2
    );
    rebooked := public.sahay_twin_visit_action('PT-1003', gen_random_uuid(), 'book', true, next_slot);
    if rebooked->>'status' is distinct from 'booked' then
        raise exception 'Cancelled slot could not be rebooked';
    end if;
end
$$;

reset role;
do $$
begin
    if has_schema_privilege('anon', 'sahay_twin', 'usage')
        or has_schema_privilege('authenticated', 'sahay_twin', 'usage')
        or has_schema_privilege('service_role', 'sahay_twin', 'usage')
        or has_function_privilege('anon', 'public.sahay_twin_directory(text,text)', 'EXECUTE')
        or has_function_privilege('authenticated', 'public.sahay_twin_patient_summary(text,text,boolean)', 'EXECUTE')
        or not has_function_privilege('service_role', 'public.sahay_twin_visit_action(text,uuid,text,boolean,text,text,integer,text,date)', 'EXECUTE')
    then
        raise exception 'Unexpected privileges on Sahay twin objects';
    end if;
end
$$;

rollback;
select 'Sahay Twin smoke checks passed' as result;
