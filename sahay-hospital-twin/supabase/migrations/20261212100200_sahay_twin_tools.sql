-- The voice backend invokes these RPCs with its server credential. The model never receives it.

create function public.sahay_twin_directory(
    p_department text default null, p_language text default null
)
returns jsonb
language sql stable security definer set search_path = pg_catalog
as $$
    select jsonb_build_object(
        'hospital', (
            select jsonb_build_object(
                'name', name, 'city', city, 'timezone', timezone,
                'patient_instructions', patient_instructions
            ) from sahay_twin.hospital
        ),
        'doctors', coalesce(jsonb_agg(
            jsonb_build_object(
                'doctor_code', d.code, 'doctor', d.display_name,
                'department_code', dept.code, 'department', dept.name,
                'location', dept.location, 'topics', dept.topics, 'languages', d.languages
            ) order by dept.name, d.display_name
        ), '[]'::jsonb)
    )
    from sahay_twin.doctors d join sahay_twin.departments dept on dept.code = d.department_code
    where (p_department is null or dept.code = upper(p_department))
      and (p_language is null or p_language = any(d.languages));
$$;

create function public.sahay_twin_availability(
    p_day date default null, p_department text default null,
    p_doctor text default null, p_limit integer default 6
)
returns jsonb
language sql stable security definer set search_path = pg_catalog
as $$
    select jsonb_build_object(
        'timezone', 'Asia/Kolkata',
        'slots', coalesce(jsonb_agg(to_jsonb(options) order by starts_at, slot_code), '[]'::jsonb)
    )
    from (
        select s.code as slot_code, d.code as doctor_code, d.display_name as doctor,
               dept.name as department, dept.location, s.starts_at, s.ends_at
          from sahay_twin.slots s
          join sahay_twin.doctors d on d.code = s.doctor_code
          join sahay_twin.departments dept on dept.code = d.department_code
         where s.starts_at > now()
           and (p_day is null or (s.starts_at at time zone 'Asia/Kolkata')::date = p_day)
           and (p_department is null or dept.code = upper(p_department))
           and (p_doctor is null or d.code = upper(p_doctor))
           and not exists (
               select 1 from sahay_twin.appointments a
                where a.slot_code = s.code and a.status <> 'cancelled'
           )
         order by s.starts_at, s.code
         limit greatest(1, least(coalesce(p_limit, 6), 20))
    ) options;
$$;

-- The backend obtains the patient / scope from verified session context.
-- In a synthetic demo, the presenter can pre-bind a fixture in trusted configuration.
create function public.sahay_twin_patient_summary(
    p_verified_patient text, p_section text, p_report_access boolean default false
)
returns jsonb
language plpgsql stable security definer set search_path = pg_catalog
as $$
declare
    subject sahay_twin.patients%rowtype;
    payload jsonb;
begin
    select * into subject from sahay_twin.patients where code = p_verified_patient;
    if not found then
        raise exception using errcode = '42501', message = 'verification_required';
    end if;

    case p_section
        when 'visits' then
            select coalesce(jsonb_agg(to_jsonb(visits) order by starts_at desc), '[]')
              into payload
              from (
                  select a.code as appointment_code, a.version, a.status, s.starts_at,
                         d.display_name as doctor, d.code as doctor_code,
                         dept.name as department, dept.location
                    from sahay_twin.appointments a
                    join sahay_twin.slots s on s.code = a.slot_code
                    join sahay_twin.doctors d on d.code = a.doctor_code
                    join sahay_twin.departments dept on dept.code = d.department_code
                   where a.patient_code = subject.code
                   order by s.starts_at desc, a.code
                   limit 25
              ) visits;

        when 'queue' then
            select coalesce(jsonb_agg(to_jsonb(entries) order by checked_in_at, appointment_code), '[]')
              into payload
              from (
                  select a.code as appointment_code, a.checked_in_at, d.display_name as doctor,
                         dept.location, (s.starts_at at time zone 'Asia/Kolkata')::date as queue_date,
                         1 + (
                             select count(*) from sahay_twin.appointments other
                             join sahay_twin.slots other_slot on other_slot.code = other.slot_code
                             where other.doctor_code = a.doctor_code and other.status = 'checked_in'
                               and (other_slot.starts_at at time zone 'Asia/Kolkata')::date =
                                   (s.starts_at at time zone 'Asia/Kolkata')::date
                               and (other.checked_in_at, other.code) < (a.checked_in_at, a.code)
                         ) as position
                    from sahay_twin.appointments a
                    join sahay_twin.slots s on s.code = a.slot_code
                    join sahay_twin.doctors d on d.code = a.doctor_code
                    join sahay_twin.departments dept on dept.code = d.department_code
                   where a.patient_code = subject.code and a.status = 'checked_in'
                     and (s.starts_at at time zone 'Asia/Kolkata')::date =
                         (now() at time zone 'Asia/Kolkata')::date
              ) entries;

        when 'reports' then
            if p_report_access is distinct from true then
                raise exception using errcode = '42501', message = 'report_verification_required';
            end if;
            select coalesce(jsonb_agg(to_jsonb(items) order by updated_at desc), '[]')
              into payload
              from (
                  select code as report_code, title, status, revision, updated_at, released_at
                    from sahay_twin.reports where patient_code = subject.code
                   order by updated_at desc, code limit 25
              ) items;

        when 'waitlist' then
            select coalesce(jsonb_agg(to_jsonb(items) order by preferred_on), '[]')
              into payload
              from (
                  select w.code as waitlist_code, d.name as department, w.preferred_on, w.status
                    from sahay_twin.waitlist w
                    join sahay_twin.departments d on d.code = w.department_code
                   where w.patient_code = subject.code
              ) items;

        else
            raise exception using errcode = '22023', message = 'unknown_section';
    end case;

    return jsonb_build_object(
        'patient_code', subject.code, 'preferred_language', subject.preferred_language,
        'section', p_section, 'items', payload, 'as_of', now()
    );
end
$$;

create function public.sahay_twin_visit_action(
    p_verified_patient text,
    p_request_id uuid,
    p_action text,
    p_confirmed boolean,
    p_slot text default null,
    p_appointment text default null,
    p_expected_version integer default null,
    p_department text default null,
    p_preferred_on date default null
)
returns jsonb
language plpgsql security definer set search_path = pg_catalog
as $$
declare
    previous sahay_twin.actions%rowtype;
    visit sahay_twin.appointments%rowtype;
    target sahay_twin.slots%rowtype;
    waiting sahay_twin.waitlist%rowtype;
    input jsonb;
    result jsonb;
    clinic_day date := (now() at time zone 'Asia/Kolkata')::date;
begin
    perform 1 from sahay_twin.patients where code = p_verified_patient;
    if not found then
        raise exception using errcode = '42501', message = 'verification_required';
    end if;
    if p_confirmed is distinct from true then
        raise exception using errcode = '22023', message = 'readback_and_confirmation_required';
    end if;
    if p_request_id is null or p_action is null or p_action not in (
        'book', 'reschedule', 'cancel', 'check_in', 'join_waitlist'
    ) then
        raise exception using errcode = '22023', message = 'invalid_action';
    end if;
    if p_action = 'reschedule' and p_slot is null then
        raise exception using errcode = '22023', message = 'slot_required';
    end if;

    input := jsonb_build_object(
        'action', p_action, 'slot', p_slot, 'appointment', p_appointment,
        'expected_version', p_expected_version, 'department', p_department, 'preferred_on', p_preferred_on
    );
    insert into sahay_twin.actions (request_id, patient_code, request)
    values (p_request_id, p_verified_patient, input) on conflict do nothing;
    select * into previous from sahay_twin.actions where request_id = p_request_id for update;
    if previous.patient_code <> p_verified_patient or previous.request <> input then
        raise exception using errcode = '22023', message = 'request_key_conflict';
    end if;
    if previous.receipt is not null then
        return previous.receipt;
    end if;

    if p_action in ('reschedule', 'cancel', 'check_in') then
        select * into visit from sahay_twin.appointments a
         where a.code = p_appointment and a.patient_code = p_verified_patient for update;
        if not found then
            raise exception using errcode = 'P0002', message = 'appointment_not_found';
        end if;
        if visit.version is distinct from p_expected_version then
            raise exception using errcode = '22023', message = 'appointment_changed';
        end if;
        if visit.status <> 'booked' then
            raise exception using errcode = '22023', message = 'appointment_not_booked';
        end if;
    end if;

    if p_action in ('book', 'reschedule') then
        -- Every request for a particular target slot serializes at this row lock.
        select * into target from sahay_twin.slots where code = p_slot for update;
        if not found or target.starts_at <= now() then
            raise exception using errcode = 'P0002', message = 'slot_unavailable';
        end if;
        if exists (
            select 1 from sahay_twin.appointments a
             where a.slot_code = target.code and a.status <> 'cancelled'
               and a.code is distinct from visit.code
        ) then
            raise exception using errcode = '23505', message = 'slot_unavailable';
        end if;
    end if;

    case p_action
        when 'book' then
            insert into sahay_twin.appointments (code, patient_code, doctor_code, slot_code, status)
            values ('APT-' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 16)),
                    p_verified_patient, target.doctor_code, target.code, 'booked')
            returning * into visit;

        when 'reschedule' then
            update sahay_twin.appointments
               set slot_code = target.code, doctor_code = target.doctor_code,
                   version = version + 1, updated_at = now()
             where code = visit.code returning * into visit;

        when 'cancel' then
            update sahay_twin.appointments
               set status = 'cancelled', version = version + 1, updated_at = now()
             where code = visit.code returning * into visit;

        when 'check_in' then
            if not exists (
                select 1 from sahay_twin.slots
                 where code = visit.slot_code and (starts_at at time zone 'Asia/Kolkata')::date = clinic_day
            ) then
                raise exception using errcode = '22023', message = 'same_day_check_in_only';
            end if;
            update sahay_twin.appointments
               set status = 'checked_in', checked_in_at = now(),
                   version = version + 1, updated_at = now()
             where code = visit.code returning * into visit;

        when 'join_waitlist' then
            if p_preferred_on is null or p_preferred_on < clinic_day or not exists (
                select 1 from sahay_twin.departments where code = p_department
            ) then
                raise exception using errcode = '22023', message = 'invalid_waitlist_preference';
            end if;
            insert into sahay_twin.waitlist as w (code, patient_code, department_code, preferred_on, status)
            values ('WL-' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 16)),
                    p_verified_patient, p_department, p_preferred_on, 'waiting')
            on conflict (patient_code, department_code, preferred_on)
            do update set status = case when w.status = 'closed' then 'waiting' else w.status end
            returning * into waiting;
    end case;

    if p_action = 'join_waitlist' then
        result := jsonb_build_object(
            'status', waiting.status, 'waitlist_code', waiting.code, 'preferred_on', waiting.preferred_on
        );
    else
        select jsonb_build_object(
            'status', visit.status, 'appointment_code', visit.code, 'version', visit.version,
            'slot_code', visit.slot_code, 'starts_at', s.starts_at, 'doctor', d.display_name,
            'department', dept.name, 'location', dept.location, 'timezone', 'Asia/Kolkata'
        ) into result
        from sahay_twin.slots s
        join sahay_twin.doctors d on d.code = s.doctor_code
        join sahay_twin.departments dept on dept.code = d.department_code
        where s.code = visit.slot_code;
    end if;

    update sahay_twin.actions set receipt = result where request_id = p_request_id;
    return result;
end
$$;

revoke all on function public.sahay_twin_directory(text, text) from public, anon, authenticated;
revoke all on function public.sahay_twin_availability(date, text, text, integer) from public, anon, authenticated;
revoke all on function public.sahay_twin_patient_summary(text, text, boolean) from public, anon, authenticated;
revoke all on function public.sahay_twin_visit_action(text, uuid, text, boolean, text, text, integer, text, date)
    from public, anon, authenticated;
grant execute on function public.sahay_twin_directory(text, text) to service_role;
grant execute on function public.sahay_twin_availability(date, text, text, integer) to service_role;
grant execute on function public.sahay_twin_patient_summary(text, text, boolean) to service_role;
grant execute on function public.sahay_twin_visit_action(text, uuid, text, boolean, text, text, integer, text, date)
    to service_role;
