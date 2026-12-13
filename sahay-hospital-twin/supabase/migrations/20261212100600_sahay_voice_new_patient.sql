-- Allow new callers (new_patient = true) to register and confirm bookings cleanly
-- while still verifying existing returning patients strictly by name + date_of_birth.

create or replace function public.sahay_twin_voice_patient_or_create(
    p_name text,
    p_birth_date date,
    p_allow_create boolean default false
)
returns jsonb
language plpgsql security definer set search_path = pg_catalog
as $$
declare
    clean_name text := btrim(coalesce(p_name, ''));
    matched_count integer := 0;
    found_code text;
    found_name text;
    next_code text;
begin
    if clean_name = '' or p_birth_date is null then
        return null;
    end if;

    select count(*), min(code), min(display_name)
      into matched_count, found_code, found_name
      from sahay_twin.patients
     where date_of_birth = p_birth_date
       and regexp_replace(lower(display_name), '[^[:alnum:]]', '', 'g') =
           regexp_replace(lower(clean_name), '[^[:alnum:]]', '', 'g');

    if matched_count = 1 then
        return jsonb_build_object('patient_code', found_code, 'name', found_name);
    end if;

    if not coalesce(p_allow_create, false) then
        return null;
    end if;

    next_code := 'PT-' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 6));
    insert into sahay_twin.patients(code, display_name, date_of_birth, preferred_language, household_ref)
    values (next_code, clean_name, p_birth_date, 'en-IN', 'VOICE-NEW-' || next_code);

    return jsonb_build_object('patient_code', next_code, 'name', clean_name, 'created', true);
end
$$;

revoke all on function public.sahay_twin_voice_patient_or_create(text, date, boolean)
    from public, anon, authenticated, service_role;
grant execute on function public.sahay_twin_voice_patient_or_create(text, date, boolean)
    to service_role;
