create table sahay_twin.gmail_demo_reports (
    report_code text not null,
    report_revision integer not null,
    file_hash text not null check (file_hash ~ '^[a-f0-9]{64}$'),
    primary key(report_code,report_revision),
    foreign key (report_code,report_revision) references sahay_twin.document_versions(report_code,revision)
);
create table sahay_twin.gmail_demo_deliveries (
    id uuid primary key default gen_random_uuid(),
    request_ref text not null references sahay_twin.report_requests(reference),
    patient_code text not null references sahay_twin.patients(code),
    file_hash text not null,
    destination text not null,
    state text not null default 'sending' check (state in ('sending','accepted','rejected','unconfirmed')),
    provider_ref text,
    created_at timestamptz not null default now(),
    finished_at timestamptz
);
create index gmail_demo_by_patient on sahay_twin.gmail_demo_deliveries(patient_code,created_at desc);
create index gmail_demo_by_request on sahay_twin.gmail_demo_deliveries(request_ref,created_at desc);
alter table sahay_twin.gmail_demo_reports enable row level security;
alter table sahay_twin.gmail_demo_deliveries enable row level security;
revoke all on sahay_twin.gmail_demo_reports,sahay_twin.gmail_demo_deliveries from public,anon,authenticated,service_role;

-- Pin the reviewed synthetic PDF byte for byte. Uploading a new version does not enroll it.
insert into sahay_twin.gmail_demo_reports(report_code,report_revision,file_hash)
select v.report_code,v.revision,u.file_hash from sahay_twin.document_versions v
join sahay_twin.document_uploads u on u.id=v.upload_id join sahay_twin.reports r on r.code=v.report_code
where r.code='RPT-2001' and r.patient_code='PT-1001' and u.patient_code=r.patient_code and v.revision=2
  and u.file_hash='5b7adee322febea02ba2af2227707d87311cadef79e33557cb0bc879618cfce2' and u.mime_type='application/pdf';

create function sahay_twin.gmail_demo_candidate(p_patient text,p_category text) returns jsonb
language sql stable set search_path=pg_catalog as $$
    with matches as (
        select r.code,r.revision,u.object_path,d.file_hash
        from sahay_twin.reports r
        join sahay_twin.document_versions v on v.report_code=r.code and v.revision=r.revision
        join sahay_twin.document_uploads u on u.id=v.upload_id and u.patient_code=r.patient_code
        left join sahay_twin.gmail_demo_reports d on d.report_code=r.code and d.report_revision=r.revision
          and d.file_hash=u.file_hash and u.mime_type='application/pdf'
        where r.patient_code=p_patient and r.status='released' and case p_category
          when 'blood' then r.title ~* '\m(cbc|blood|haemogram|hemogram|haematology|hematology)\M'
          when 'lab' then r.title ~* '\m(lab|laboratory|cbc|blood|haemogram|hemogram|lipid)\M'
          else true end
        limit 2
    )
    select to_jsonb(m) from matches m where m.file_hash is not null and (select count(*) from matches)=1;
$$;

create function public.sahay_twin_gmail_demo_available(p_patient text) returns boolean
language sql stable security definer set search_path=pg_catalog as $$
    select sahay_twin.gmail_demo_candidate(p_patient,'blood') is not null;
$$;

create function public.sahay_twin_gmail_demo_claim(p_request text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare ticket sahay_twin.report_requests; candidate jsonb; address text;
        previous sahay_twin.gmail_demo_deliveries; job_id uuid;
begin
    select * into ticket from sahay_twin.report_requests where reference=p_request;
    if not found or ticket.reviewed_at is not null then return '{"email_status":"review"}'; end if;
    select email into address from sahay_twin.patients where code=ticket.patient_code for update;
    candidate:=sahay_twin.gmail_demo_candidate(ticket.patient_code,ticket.category);
    if candidate is null then return '{"email_status":"not_demo"}'; end if;
    if not sahay_twin.report_email_allowed(ticket.patient_code,address) then return '{"email_status":"review"}'; end if;
    perform 1 from sahay_twin.reports where code=candidate->>'code' and revision=(candidate->>'revision')::int
      and status='released' and patient_code=ticket.patient_code for share;
    if not found then return '{"email_status":"review"}'; end if;
    select * into previous from sahay_twin.gmail_demo_deliveries j
      where j.patient_code=ticket.patient_code and j.destination=address and j.file_hash=candidate->>'file_hash'
        and j.created_at>now()-interval '15 minutes' and j.state in ('sending','accepted','unconfirmed')
      order by j.created_at desc limit 1;
    if found then
        return jsonb_build_object('email_status',case when previous.state='accepted' then 'already_attachment_accepted' else 'review' end);
    end if;
    if (select count(*) from sahay_twin.gmail_demo_deliveries j where j.patient_code=ticket.patient_code
          and j.created_at>now()-interval '1 hour')>=3 then return '{"email_status":"review"}'; end if;
    insert into sahay_twin.gmail_demo_deliveries(request_ref,patient_code,file_hash,destination)
      values(p_request,ticket.patient_code,candidate->>'file_hash',address) returning id into job_id;
    return jsonb_build_object('email_status','attach','job_id',job_id,'destination',address,
                              'object_path',candidate->>'object_path','file_hash',candidate->>'file_hash');
end $$;

create function public.sahay_twin_gmail_demo_finish(p_job uuid,p_state text,p_receipt text default null) returns void
language plpgsql security definer set search_path=pg_catalog as $$
begin
    if p_state not in ('accepted','rejected','unconfirmed') or (p_state='accepted' and coalesce(p_receipt,'')='')
    then raise exception using message='invalid_staff_change'; end if;
    update sahay_twin.gmail_demo_deliveries set state=p_state,provider_ref=left(p_receipt,100),finished_at=now()
      where id=p_job and state='sending';
end $$;

create or replace function public.sahay_twin_staff_report_requests(p_actor text,p_complete text default null) returns jsonb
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
      select rr.reference,rr.patient_code,p.display_name,rr.category,rr.requested_at,rr.reviewed_at,
        (select mail.state from (
          select j.state,j.created_at from sahay_twin.report_email_jobs j
          join sahay_twin.report_pickup_codes c on c.digest=j.pickup_digest where c.request_ref=rr.reference
          union all select d.state,d.created_at from sahay_twin.gmail_demo_deliveries d where d.request_ref=rr.reference
        ) mail order by mail.created_at desc limit 1) as email_status
      from sahay_twin.report_requests rr join sahay_twin.patients p on p.code=rr.patient_code
      order by (rr.reviewed_at is not null),rr.requested_at desc,rr.reference limit 100
    ) r),'[]'));
end $$;

revoke all on function public.sahay_twin_gmail_demo_available(text), public.sahay_twin_gmail_demo_claim(text),
    public.sahay_twin_gmail_demo_finish(uuid,text,text) from public,anon,authenticated;
grant execute on function public.sahay_twin_gmail_demo_available(text), public.sahay_twin_gmail_demo_claim(text),
    public.sahay_twin_gmail_demo_finish(uuid,text,text) to service_role;
