-- Server-only compatibility layer for the existing voice worker.
create table sahay_twin.voice_access (
    digest text primary key check (digest ~ '^[0-9a-f]{64}$'),
    label text not null,
    created_at timestamptz not null default now()
);

create table sahay_twin.voice_holds (
    slot_code text primary key references sahay_twin.slots(code),
    hold_id uuid not null unique default gen_random_uuid(),
    request_id uuid not null unique,
    expires_at timestamptz not null
);

create table sahay_twin.voice_call_metrics (
    call_id text primary key check (call_id ~ '^[A-Za-z0-9_-]{1,80}$'),
    mode text check (mode in ('local', 'telephony')),
    outcome text check (outcome in ('booked', 'escalated', 'abandoned')),
    turns integer not null check (turns between 0 and 10000),
    tool_total integer not null check (tool_total between 0 and 10000),
    tool_success integer not null check (tool_success between 0 and tool_total),
    received_at timestamptz not null default now()
);

alter table sahay_twin.voice_access enable row level security;
alter table sahay_twin.voice_holds enable row level security;
alter table sahay_twin.voice_call_metrics enable row level security;
revoke all on sahay_twin.voice_access, sahay_twin.voice_holds, sahay_twin.voice_call_metrics
    from public, anon, authenticated, service_role;

create function public.sahay_twin_voice_authorize(p_digest text)
returns boolean
language sql stable security definer set search_path = pg_catalog
as $$
    select exists (select 1 from sahay_twin.voice_access where digest = p_digest);
$$;

create function public.sahay_twin_voice_patient(p_name text, p_birth_date date)
returns jsonb
language sql stable security definer set search_path = pg_catalog
as $$
    select case when count(*) = 1 then
        jsonb_build_object('patient_code', min(code), 'name', min(display_name))
    else null end
    from sahay_twin.patients
    where date_of_birth = p_birth_date
      and regexp_replace(lower(display_name), '[^[:alnum:]]', '', 'g') =
          regexp_replace(lower(p_name), '[^[:alnum:]]', '', 'g');
$$;

create function public.sahay_twin_voice_hold(p_slot text, p_request uuid)
returns jsonb
language plpgsql security definer set search_path = pg_catalog
as $$
declare
    existing sahay_twin.voice_holds;
    slot sahay_twin.slots;
begin
    select * into slot from sahay_twin.slots where code = p_slot for update;
    if not found or slot.starts_at <= clock_timestamp() then
        raise exception using errcode = 'P0002', message = 'slot_unavailable';
    end if;
    select * into existing from sahay_twin.voice_holds where slot_code = p_slot;
    if existing.expires_at > clock_timestamp() and existing.request_id = p_request then
        return to_jsonb(existing) - 'request_id';
    end if;
    if existing.expires_at > clock_timestamp() or exists (
        select 1 from sahay_twin.appointments where slot_code=p_slot and status <> 'cancelled'
    ) then
        raise exception using errcode = '23505', message = 'slot_unavailable';
    end if;
    insert into sahay_twin.voice_holds(slot_code,request_id,expires_at)
    values(p_slot,p_request,clock_timestamp()+interval '120 seconds')
    on conflict(slot_code) do update
    set request_id=excluded.request_id, expires_at=excluded.expires_at, hold_id=gen_random_uuid()
    returning * into existing;
    return to_jsonb(existing) - 'request_id';
end
$$;

-- All ways to create or move an active visit respect the phone agent's hold.
create function sahay_twin.guard_voice_hold()
returns trigger
language plpgsql set search_path = pg_catalog
as $$
begin
    if new.status <> 'cancelled' and exists (
        select 1 from sahay_twin.voice_holds
         where slot_code=new.slot_code and expires_at>clock_timestamp()
    ) then
        raise exception using errcode = '23505', message = 'slot_unavailable';
    end if;
    return new;
end
$$;
revoke all on function sahay_twin.guard_voice_hold() from public, anon, authenticated, service_role;
create trigger guard_voice_hold before insert or update of slot_code on sahay_twin.appointments
for each row execute function sahay_twin.guard_voice_hold();

create function public.sahay_twin_voice_confirm(p_hold uuid, p_patient text)
returns jsonb
language plpgsql security definer set search_path = pg_catalog
as $$
declare
    selected_slot text;
    held sahay_twin.voice_holds;
    previous sahay_twin.actions;
begin
    select slot_code into selected_slot from sahay_twin.voice_holds where hold_id=p_hold;
    if selected_slot is not null then
        perform 1 from sahay_twin.slots where code=selected_slot for update;
    end if;
    select * into previous from sahay_twin.actions where request_id=p_hold;
    if previous.receipt is not null then
        if previous.patient_code <> p_patient or previous.request->>'action' <> 'book' then
            raise exception using errcode = '42501', message = 'verification_required';
        end if;
        return previous.receipt;
    end if;
    select * into held from sahay_twin.voice_holds
     where hold_id=p_hold and expires_at>clock_timestamp();
    if not found then
        raise exception using errcode = '23505', message = 'hold_expired';
    end if;
    delete from sahay_twin.voice_holds where hold_id=p_hold;
    return public.sahay_twin_visit_action(p_patient,p_hold,'book',true,p_slot=>held.slot_code);
end
$$;

create function public.sahay_twin_voice_change(
    p_patient text, p_appointment text, p_action text, p_request uuid, p_slot text default null
)
returns jsonb
language plpgsql security definer set search_path = pg_catalog
as $$
declare
    visit sahay_twin.appointments;
    previous sahay_twin.actions;
begin
    if p_action is null or p_action not in ('cancel','reschedule') then
        raise exception using errcode = '22023', message = 'invalid_action';
    end if;
    select * into visit from sahay_twin.appointments
     where code=p_appointment and patient_code=p_patient for update;
    if not found then
        raise exception using errcode = 'P0002', message = 'appointment_not_found';
    end if;
    select * into previous from sahay_twin.actions where request_id=p_request;
    if previous.receipt is not null then
        if previous.patient_code <> p_patient or previous.request->>'action' <> p_action
           or previous.request->>'appointment' <> p_appointment
           or previous.request->>'slot' is distinct from p_slot then
            raise exception using errcode = '22023', message = 'request_key_conflict';
        end if;
        return previous.receipt;
    end if;
    if p_action='cancel' and visit.status='cancelled' then
        return jsonb_build_object('appointment_code',visit.code,'status',visit.status);
    end if;
    return public.sahay_twin_visit_action(p_patient,p_request,p_action,true,p_slot,p_appointment,visit.version);
end
$$;

create function public.sahay_twin_voice_metrics(
    p_call_id text, p_mode text, p_outcome text, p_turns integer, p_tool_total integer, p_tool_success integer
)
returns void
language sql security definer set search_path = pg_catalog
as $$
    insert into sahay_twin.voice_call_metrics(call_id,mode,outcome,turns,tool_total,tool_success)
    values(p_call_id,p_mode,p_outcome,p_turns,p_tool_total,p_tool_success)
    on conflict(call_id) do update set mode=excluded.mode, outcome=excluded.outcome, turns=excluded.turns,
        tool_total=excluded.tool_total, tool_success=excluded.tool_success, received_at=now();
$$;

revoke all on function public.sahay_twin_voice_authorize(text) from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_voice_patient(text,date) from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_voice_hold(text,uuid) from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_voice_confirm(uuid,text) from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_voice_change(text,text,text,uuid,text) from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_voice_metrics(text,text,text,integer,integer,integer)
    from public, anon, authenticated, service_role;
grant execute on function public.sahay_twin_voice_authorize(text) to service_role;
grant execute on function public.sahay_twin_voice_patient(text,date) to service_role;
grant execute on function public.sahay_twin_voice_hold(text,uuid) to service_role;
grant execute on function public.sahay_twin_voice_confirm(uuid,text) to service_role;
grant execute on function public.sahay_twin_voice_change(text,text,text,uuid,text) to service_role;
grant execute on function public.sahay_twin_voice_metrics(text,text,text,integer,integer,integer) to service_role;

create or replace function public.sahay_twin_availability(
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
               select 1 from sahay_twin.voice_holds h
                where h.slot_code = s.code and h.expires_at > now()
           )
           and not exists (
               select 1 from sahay_twin.appointments a
                where a.slot_code = s.code and a.status <> 'cancelled'
           )
         order by s.starts_at, s.code
         limit greatest(1, least(coalesce(p_limit, 6), 20))
    ) options;
$$;
