create table sahay_twin.report_requests (
    reference text primary key default ('RR-' || upper(replace(gen_random_uuid()::text,'-',''))),
    patient_code text not null references sahay_twin.patients(code),
    category text not null check (category in ('blood','lab','report')),
    requested_at timestamptz not null default now(),
    reviewed_at timestamptz,
    reviewed_by text
);
create unique index one_open_request_per_report_category on sahay_twin.report_requests(patient_code,category)
    where reviewed_at is null;
alter table sahay_twin.report_requests enable row level security;
revoke all on sahay_twin.report_requests from public, anon, authenticated, service_role;

create function public.sahay_twin_voice_request_report(p_patient text,p_category text) returns jsonb
language sql security definer set search_path=pg_catalog as $$
    insert into sahay_twin.report_requests(patient_code,category) values(p_patient,p_category)
    on conflict (patient_code,category) where reviewed_at is null do update set category=excluded.category
    returning jsonb_build_object('reference',reference,'status','queued');
$$;

create function public.sahay_twin_staff_report_requests(p_actor text,p_complete text default null) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;
    if p_complete is not null then
        update sahay_twin.report_requests set reviewed_at=now(),reviewed_by=p_actor
        where reference=p_complete and reviewed_at is null;
        if found then
            insert into sahay_twin.staff_audit(actor,action,entity,target)
            values(p_actor,'review','report_request',p_complete);
        elsif not exists(select 1 from sahay_twin.report_requests where reference=p_complete) then
            raise exception using message='invalid_staff_change';
        end if;
    end if;
    return jsonb_build_object('requests',coalesce((select jsonb_agg(to_jsonb(r)) from (
      select rr.reference,rr.patient_code,p.display_name,rr.category,rr.requested_at,rr.reviewed_at
      from sahay_twin.report_requests rr join sahay_twin.patients p on p.code=rr.patient_code
      order by (rr.reviewed_at is not null),rr.requested_at desc,rr.reference limit 100
    ) r),'[]'));
end $$;

revoke all on function public.sahay_twin_voice_request_report(text,text),
    public.sahay_twin_staff_report_requests(text,text) from public, anon, authenticated;
grant execute on function public.sahay_twin_voice_request_report(text,text),
    public.sahay_twin_staff_report_requests(text,text) to service_role;
