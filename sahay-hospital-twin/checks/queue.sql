-- Queue positions belong to a doctor and the current hospital day.
-- Build dated fixtures inside the transaction so the check can run after midnight IST.
begin;

do $$
declare
    today date := (now() at time zone 'Asia/Kolkata')::date;
    dept text;
    patient_queue jsonb;
    desk_queue jsonb;
begin
    select code into strict dept from sahay_twin.departments order by code limit 1;
    insert into sahay_twin.doctors (code, department_code, display_name, languages, consultation_minutes)
    values ('QA-QUEUE-A', dept, 'Queue QA Doctor A', array['en-IN'], 20),
           ('QA-QUEUE-B', dept, 'Queue QA Doctor B', array['en-IN'], 20);
    insert into sahay_twin.patients (code, display_name, date_of_birth, preferred_language, household_ref)
    select 'QA-QUEUE-' || num, 'Queue QA Patient ' || num, date '1980-01-01', 'en-IN', 'QUEUE-TEST'
    from generate_series(1, 5) num;

    insert into sahay_twin.slots (code, doctor_code, starts_at, ends_at)
    select slot_code, doctor_code, starts_at, starts_at + interval '20 minutes'
    from (values
        ('QA-QUEUE-S1', 'QA-QUEUE-A', (today + time '09:30') at time zone 'Asia/Kolkata'),
        ('QA-QUEUE-S2', 'QA-QUEUE-A', (today + time '09:10') at time zone 'Asia/Kolkata'),
        ('QA-QUEUE-S3', 'QA-QUEUE-A', (today + time '09:50') at time zone 'Asia/Kolkata'),
        ('QA-QUEUE-Y1', 'QA-QUEUE-A', (today - 1 + time '09:10') at time zone 'Asia/Kolkata'),
        ('QA-QUEUE-S4', 'QA-QUEUE-B', (today + time '09:10') at time zone 'Asia/Kolkata')
    ) as fixture(slot_code, doctor_code, starts_at);

    insert into sahay_twin.appointments (code, patient_code, doctor_code, slot_code, status, checked_in_at)
    values
        ('QA-QUEUE-A1', 'QA-QUEUE-1', 'QA-QUEUE-A', 'QA-QUEUE-S1', 'checked_in', now() - interval '15 minutes'),
        ('QA-QUEUE-A2', 'QA-QUEUE-2', 'QA-QUEUE-A', 'QA-QUEUE-S2', 'checked_in', now() - interval '8 minutes'),
        ('QA-QUEUE-A3', 'QA-QUEUE-3', 'QA-QUEUE-A', 'QA-QUEUE-S3', 'checked_in', now() - interval '8 minutes'),
        ('QA-QUEUE-Y1', 'QA-QUEUE-4', 'QA-QUEUE-A', 'QA-QUEUE-Y1', 'checked_in', now() - interval '1 day'),
        ('QA-QUEUE-B1', 'QA-QUEUE-5', 'QA-QUEUE-B', 'QA-QUEUE-S4', 'checked_in', now() - interval '20 minutes');

    set local role service_role;
    patient_queue := public.sahay_twin_patient_summary('QA-QUEUE-2', 'queue')->'items';
    if jsonb_array_length(patient_queue) is distinct from 1
       or (patient_queue->0->>'position')::integer is distinct from 2
       or patient_queue->0->>'appointment_code' is distinct from 'QA-QUEUE-A2' then
        raise exception 'Patient queue does not use check-in order within today and doctor: %', patient_queue;
    end if;
    if public.sahay_twin_patient_summary('QA-QUEUE-4', 'queue')->'items' is distinct from '[]'::jsonb then
        raise exception 'A previous-day check-in leaked into the current patient queue';
    end if;

    select jsonb_agg(jsonb_build_array(item->>'code', (item->>'position')::integer)
                     order by item->>'doctor', (item->>'position')::integer)
    into desk_queue
    from jsonb_array_elements(public.sahay_twin_supervisor_snapshot(today)->'queue') item
    where (item->>'code') like 'QA-QUEUE-%';
    if desk_queue is distinct from '[["QA-QUEUE-A1",1],["QA-QUEUE-A2",2],["QA-QUEUE-A3",3],["QA-QUEUE-B1",1]]'::jsonb then
        raise exception 'Supervisor queue order, tie-break, or doctor partition is wrong: %', desk_queue;
    end if;
end
$$;

rollback;
select 'Sahay queue checks passed' as result;
