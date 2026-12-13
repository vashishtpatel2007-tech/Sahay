create table sahay_twin.report_email_jobs (
    pickup_digest text primary key references sahay_twin.report_pickup_codes(digest),
    patient_code text not null references sahay_twin.patients(code),
    destination text not null,
    state text not null default 'sending' check (state in ('sending','accepted','rejected','unconfirmed')),
    provider_ref text,
    created_at timestamptz not null default now(),
    finished_at timestamptz
);
create index recent_patient_report_email on sahay_twin.report_email_jobs(patient_code,created_at desc);
alter table sahay_twin.report_email_jobs enable row level security;
revoke all on sahay_twin.report_email_jobs from public, anon, authenticated, service_role;

create function sahay_twin.report_email_allowed(p_patient text,p_email text) returns boolean
language sql stable set search_path=pg_catalog as $$
    select exists(select 1 from sahay_twin.patients p join sahay_twin.patient_channel_permissions c on c.patient_code=p.code
      where p.code=p_patient and p.email=p_email and c.destination=p_email and c.channel='email'
        and c.purpose='report_ready' and c.revoked_at is null and c.verified_at<=now() and c.granted_at<=now());
$$;

create function sahay_twin.revoke_report_email_on_address_change() returns trigger
language plpgsql set search_path=pg_catalog as $$
begin
    if new.email is distinct from old.email then
        update sahay_twin.patient_channel_permissions set revoked_at=now()
          where patient_code=new.code and channel='email' and purpose='report_ready' and revoked_at is null
            and destination not like 'demo:%';
        update sahay_twin.report_pickup_codes c set revoked_at=now() from sahay_twin.report_email_jobs j
          where j.pickup_digest=c.digest and j.patient_code=new.code and c.revoked_at is null and c.redeemed_at is null;
    end if;
    return new;
end $$;
create trigger revoke_report_email_on_address_change after update of email on sahay_twin.patients
  for each row execute function sahay_twin.revoke_report_email_on_address_change();

create function public.sahay_twin_staff_report_email(p_actor text,p_patient text,p_email text default null,p_enabled boolean default null) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare address text;
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;
    select email into address from sahay_twin.patients where code=p_patient for update;
    if not found then raise exception using message='invalid_staff_change'; end if;
    if p_enabled is not null then
        if p_enabled then
            if address is null or address is distinct from p_email then raise exception using message='feed_conflict'; end if;
            insert into sahay_twin.patient_channel_permissions(patient_code,channel,purpose,destination,verified_at,granted_at)
            values(p_patient,'email','report_ready',address,now(),now())
            on conflict(patient_code,channel,purpose) do update set destination=excluded.destination,
                verified_at=excluded.verified_at,granted_at=excluded.granted_at,revoked_at=null;
        else
            update sahay_twin.patient_channel_permissions set revoked_at=now()
              where patient_code=p_patient and channel='email' and purpose='report_ready' and revoked_at is null
                and destination not like 'demo:%';
            update sahay_twin.report_pickup_codes c set revoked_at=now()
              from sahay_twin.report_email_jobs j where j.pickup_digest=c.digest and j.patient_code=p_patient
                and c.revoked_at is null and c.redeemed_at is null;
        end if;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
          values(p_actor,case when p_enabled then 'verify_report_email' else 'revoke_report_email' end,'patient',p_patient);
    end if;
    return jsonb_build_object('email',address,'enabled',sahay_twin.report_email_allowed(p_patient,address));
end $$;

create function public.sahay_twin_report_email_claim(p_request text,p_digest text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare ticket sahay_twin.report_requests; selected sahay_twin.reports;
        address text; candidates text[]; previous text;
begin
    select * into ticket from sahay_twin.report_requests where reference=p_request;
    if not found or ticket.reviewed_at is not null then return '{"email_status":"review"}'; end if;
    select email into address from sahay_twin.patients where code=ticket.patient_code for update;
    if not sahay_twin.report_email_allowed(ticket.patient_code,address) then return '{"email_status":"review"}'; end if;
    select array_agg(r.code) into candidates from (
        select r.code from sahay_twin.reports r join sahay_twin.document_versions v
          on v.report_code=r.code and v.revision=r.revision
        where r.patient_code=ticket.patient_code and r.status='released' and case ticket.category
          when 'blood' then r.title ~* '\m(cbc|blood|haemogram|hemogram|haematology|hematology)\M'
          when 'lab' then r.title ~* '\m(lab|laboratory|cbc|blood|haemogram|hemogram|lipid)\M'
          else true end
        limit 2
    ) r;
    if coalesce(cardinality(candidates),0)<>1 then return '{"email_status":"review"}'; end if;
    select * into selected from sahay_twin.reports r where r.code=candidates[1] and r.status='released' for share;
    if not found or not exists(select 1 from sahay_twin.document_versions v
      where v.report_code=selected.code and v.revision=selected.revision) then return '{"email_status":"review"}'; end if;
    select j.state into previous from sahay_twin.report_email_jobs j join sahay_twin.report_pickup_codes c on c.digest=j.pickup_digest
      where j.patient_code=ticket.patient_code and j.destination=address and c.report_code=selected.code
        and c.report_revision=selected.revision and c.expires_at>now() and c.revoked_at is null
      order by j.created_at desc limit 1;
    if found then
        return jsonb_build_object('email_status',case when previous='accepted' then 'already_accepted' else 'review' end);
    end if;
    if (select count(*) from sahay_twin.report_email_jobs j where j.patient_code=ticket.patient_code
          and j.created_at>now()-interval '1 hour')>=3 then return '{"email_status":"review"}'; end if;
    insert into sahay_twin.report_pickup_codes(digest,request_ref,report_code,report_revision,expires_at)
      values(p_digest,p_request,selected.code,selected.revision,now()+interval '15 minutes');
    insert into sahay_twin.report_email_jobs(pickup_digest,patient_code,destination) values(p_digest,ticket.patient_code,address);
    return jsonb_build_object('email_status','send','destination',address);
end $$;

create function public.sahay_twin_report_email_finish(p_digest text,p_state text,p_receipt text default null) returns void
language plpgsql security definer set search_path=pg_catalog as $$
begin
    if p_state not in ('accepted','rejected','unconfirmed') or (p_state='accepted' and coalesce(p_receipt,'')='')
    then raise exception using message='invalid_staff_change'; end if;
    update sahay_twin.report_email_jobs set state=p_state,provider_ref=left(p_receipt,100),finished_at=now()
      where pickup_digest=p_digest and state='sending';
    if found and p_state='rejected' then
        update sahay_twin.report_pickup_codes set revoked_at=now() where digest=p_digest and revoked_at is null;
    end if;
end $$;

create or replace function public.sahay_twin_report_pickup(p_digest text,p_consume boolean default false) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare pickup sahay_twin.report_pickup_codes; email_job sahay_twin.report_email_jobs; file jsonb;
begin
    select * into pickup from sahay_twin.report_pickup_codes where digest=p_digest;
    if not found or pickup.expires_at<=clock_timestamp() or pickup.redeemed_at is not null or pickup.revoked_at is not null
    then raise exception using message='document_unavailable'; end if;
    select * into email_job from sahay_twin.report_email_jobs where pickup_digest=p_digest;
    if found then
        perform 1 from sahay_twin.patients where code=email_job.patient_code for share;
        if email_job.state='rejected' or not sahay_twin.report_email_allowed(email_job.patient_code,email_job.destination)
        then raise exception using message='document_unavailable'; end if;
    end if;
    select jsonb_build_object('object_path',u.object_path,'file_name',u.file_name,'mime_type',u.mime_type) into file
    from sahay_twin.reports r join sahay_twin.document_versions v on v.report_code=r.code and v.revision=r.revision
      join sahay_twin.document_uploads u on u.id=v.upload_id
    where r.code=pickup.report_code and r.status='released' and r.revision=pickup.report_revision for share of r;
    if not found then raise exception using message='document_unavailable'; end if;
    if p_consume then
        update sahay_twin.report_pickup_codes set redeemed_at=now() where digest=p_digest
          and expires_at>clock_timestamp() and redeemed_at is null and revoked_at is null;
        if not found then raise exception using message='document_unavailable'; end if;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
          values('report-pickup','redeem_pickup','report_request',pickup.request_ref);
    end if;
    return file;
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
        (select j.state from sahay_twin.report_email_jobs j join sahay_twin.report_pickup_codes c on c.digest=j.pickup_digest
          where c.request_ref=rr.reference order by j.created_at desc limit 1) as email_status
      from sahay_twin.report_requests rr join sahay_twin.patients p on p.code=rr.patient_code
      order by (rr.reviewed_at is not null),rr.requested_at desc,rr.reference limit 100
    ) r),'[]'));
end $$;

revoke all on function public.sahay_twin_staff_report_email(text,text,text,boolean), public.sahay_twin_report_email_claim(text,text),
    public.sahay_twin_report_email_finish(text,text,text) from public, anon, authenticated;
grant execute on function public.sahay_twin_staff_report_email(text,text,text,boolean), public.sahay_twin_report_email_claim(text,text),
    public.sahay_twin_report_email_finish(text,text,text) to service_role;
