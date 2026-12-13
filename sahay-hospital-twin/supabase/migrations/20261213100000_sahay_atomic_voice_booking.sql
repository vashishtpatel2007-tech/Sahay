create function public.sahay_twin_voice_book(p_hold uuid,p_name text,p_birth_date date,p_new_patient boolean)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare
    clean_name text:=btrim(coalesce(p_name,''));
    identity_name text:=regexp_replace(lower(clean_name),'[^[:alnum:]]','','g');
    match_count int;
    patient_id text;
    display text;
    receipt jsonb;
begin
    if identity_name='' or length(clean_name)>100 or p_birth_date is null or p_birth_date>(now() at time zone 'Asia/Kolkata')::date
    then raise exception using message='verification_required'; end if;
    -- Concurrent registrations of the same identity share the same lock and patient row.
    perform pg_advisory_xact_lock(hashtextextended(identity_name||'/'||p_birth_date::text,4836));
    select count(*),min(code),min(display_name) into match_count,patient_id,display
    from sahay_twin.patients where date_of_birth=p_birth_date
       and regexp_replace(lower(display_name),'[^[:alnum:]]','','g')=identity_name;
    if match_count>1 or (match_count=0 and p_new_patient is distinct from true)
    then raise exception using message='verification_required'; end if;
    if match_count=0 then
        patient_id:='PT-'||upper(replace(gen_random_uuid()::text,'-',''));
        display:=clean_name;
        insert into sahay_twin.patients(code,display_name,date_of_birth,preferred_language,household_ref)
        values(patient_id,display,p_birth_date,'en-IN','VOICE-NEW-'||patient_id);
    end if;
    receipt:=public.sahay_twin_voice_confirm(p_hold,patient_id);
    return receipt||jsonb_build_object('patient_name',display);
end $$;
revoke all on function public.sahay_twin_voice_book(uuid,text,date,boolean) from public,anon,authenticated;
grant execute on function public.sahay_twin_voice_book(uuid,text,date,boolean) to service_role;
