begin;
do $$
declare
    slot text;
    held uuid;
    receipt jsonb;
    patient_name text:='Synthetic Booking Check '||gen_random_uuid()::text;
begin
    begin
        perform public.sahay_twin_voice_book(gen_random_uuid(),patient_name,date '1987-05-15',true);
        raise exception 'unknown hold accepted';
    exception when others then
        if sqlerrm <> 'hold_expired' then raise; end if;
    end;
    assert not exists(select 1 from sahay_twin.patients where display_name=patient_name);
    select s.code into strict slot from sahay_twin.slots s where s.is_open and s.starts_at>now()
      and not exists(select 1 from sahay_twin.appointments a where a.slot_code=s.code and a.status<>'cancelled')
      and not exists(select 1 from sahay_twin.voice_holds h where h.slot_code=s.code and h.expires_at>now())
      order by s.starts_at,s.code limit 1;
    held:=(public.sahay_twin_voice_hold(slot,gen_random_uuid())->>'hold_id')::uuid;
    receipt:=public.sahay_twin_voice_book(held,patient_name,date '1987-05-15',true);
    assert receipt->>'appointment_code' is not null and receipt->>'slot_code'=slot;
    assert receipt=public.sahay_twin_voice_book(held,patient_name,date '1987-05-15',true);
    assert (select count(*) from sahay_twin.patients where display_name=patient_name)=1;
end $$;
rollback;
