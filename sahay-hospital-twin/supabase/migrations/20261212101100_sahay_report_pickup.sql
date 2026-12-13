create table sahay_twin.report_pickup_codes (
    digest text primary key check (digest ~ '^[a-f0-9]{64}$'),
    request_ref text not null references sahay_twin.report_requests(reference),
    report_code text not null,
    report_revision integer not null,
    expires_at timestamptz not null,
    redeemed_at timestamptz,
    revoked_at timestamptz,
    foreign key (report_code,report_revision) references sahay_twin.document_versions(report_code,revision)
);
create index pickup_codes_by_request on sahay_twin.report_pickup_codes(request_ref);
alter table sahay_twin.report_pickup_codes enable row level security;
revoke all on sahay_twin.report_pickup_codes from public, anon, authenticated, service_role;

create function public.sahay_twin_staff_issue_report_pickup(p_actor text,p_request text,p_report text,p_digest text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare patient text; released_version integer; expiry timestamptz:=now()+interval '15 minutes';
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;
    select patient_code into patient from sahay_twin.report_requests where reference=p_request for update;
    select r.revision into released_version from sahay_twin.reports r
        join sahay_twin.document_versions v on v.report_code=r.code and v.revision=r.revision
        where r.code=p_report and r.status='released' and r.patient_code=patient for share of r;
    if not found then raise exception using message='document_unavailable'; end if;
    update sahay_twin.report_pickup_codes set revoked_at=now() where request_ref=p_request
        and redeemed_at is null and revoked_at is null;
    insert into sahay_twin.report_pickup_codes(digest,request_ref,report_code,report_revision,expires_at)
        values(p_digest,p_request,p_report,released_version,expiry);
    update sahay_twin.report_requests set reviewed_at=coalesce(reviewed_at,now()),reviewed_by=coalesce(reviewed_by,p_actor)
        where reference=p_request;
    insert into sahay_twin.staff_audit(actor,action,entity,target) values(p_actor,'issue_pickup','report_request',p_request);
    return jsonb_build_object('expires_at',expiry);
end $$;

create function public.sahay_twin_report_pickup(p_digest text,p_consume boolean default false) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare pickup sahay_twin.report_pickup_codes; file jsonb;
begin
    select * into pickup from sahay_twin.report_pickup_codes where digest=p_digest;
    if not found or pickup.expires_at<=clock_timestamp() or pickup.redeemed_at is not null or pickup.revoked_at is not null
    then raise exception using message='document_unavailable'; end if;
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

revoke all on function public.sahay_twin_staff_issue_report_pickup(text,text,text,text),
    public.sahay_twin_report_pickup(text,boolean) from public, anon, authenticated;
grant execute on function public.sahay_twin_staff_issue_report_pickup(text,text,text,text),
    public.sahay_twin_report_pickup(text,boolean) to service_role;
