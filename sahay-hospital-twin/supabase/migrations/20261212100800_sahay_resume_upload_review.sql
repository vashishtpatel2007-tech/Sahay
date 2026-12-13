create index document_uploads_patient_recent on sahay_twin.document_uploads(patient_code, created_at desc);

create function public.sahay_twin_staff_pending_uploads(p_patient text,p_actor text) returns jsonb
language plpgsql security definer stable set search_path=pg_catalog as $$
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;
    return coalesce((select jsonb_agg(to_jsonb(pending) order by pending.created_at desc) from (
        select u.id,u.file_name,u.extracted_fields as fields,u.created_at,
              exists(select 1 from sahay_twin.draft_changes d where d.entity='report'
                    and d.patch->>'upload_id'=u.id::text and d.revision is null and d.discarded_at is null) as staged
        from sahay_twin.document_uploads u
        where u.patient_code=p_patient
          and not exists (select 1 from sahay_twin.document_versions v where v.upload_id=u.id)
        order by u.created_at desc limit 30
    ) pending),'[]'::jsonb);
end $$;

revoke all on function public.sahay_twin_staff_pending_uploads(text,text) from public, anon, authenticated;
grant execute on function public.sahay_twin_staff_pending_uploads(text,text) to service_role;
