-- Enroll the reviewed fictional sample for the current, released revision only.
insert into sahay_twin.gmail_demo_reports(report_code, report_revision, file_hash)
select v.report_code, v.revision, u.file_hash
from sahay_twin.reports r
join sahay_twin.document_versions v on (v.report_code, v.revision) = (r.code, r.revision)
join sahay_twin.document_uploads u on u.id = v.upload_id and u.patient_code = r.patient_code
join storage.objects o on o.bucket_id = 'sahay-patient-files' and o.name = u.object_path
where r.patient_code = 'PT-1001' and r.code = 'RPT-0FD1420C' and r.status = 'released'
  and u.mime_type = 'application/pdf'
  and u.file_hash = 'aa03137eb3d0a9afe95528cf3bb3a23deaeca4c033777b0aaadf56f3972519be'
on conflict (report_code, report_revision) do nothing;

-- An unapproved upload can use the ordinary pickup route, never the attachment route.
create or replace function sahay_twin.gmail_demo_candidate(p_patient text,p_category text) returns jsonb
language sql stable set search_path=pg_catalog as $$
    with matches as (
        select r.code,r.revision,u.object_path,d.file_hash
        from sahay_twin.reports r
        join sahay_twin.document_versions v on v.report_code=r.code and v.revision=r.revision
        join sahay_twin.document_uploads u on u.id=v.upload_id and u.patient_code=r.patient_code
        join sahay_twin.gmail_demo_reports d on d.report_code=r.code and d.report_revision=r.revision
          and d.file_hash=u.file_hash and u.mime_type='application/pdf'
        where r.patient_code=p_patient and r.status='released' and case p_category
          when 'blood' then r.title ~* '\m(cbc|blood|haemogram|hemogram|haematology|hematology)\M'
          when 'lab' then r.title ~* '\m(lab|laboratory|cbc|blood|haemogram|hemogram|lipid)\M'
          else true end
        limit 2
    )
    select to_jsonb(m) from matches m where m.file_hash is not null and (select count(*) from matches)=1;
$$;

-- Exact spelling alternatives for the fictional seed record. The DOB and uniqueness
-- requirements apply to canonical names and approved alternatives together.
create or replace function public.sahay_twin_voice_patient(p_name text, p_birth_date date)
returns jsonb
language sql stable security definer set search_path = pg_catalog as $$
    with input as (
        select regexp_replace(lower(p_name), '[^[:alnum:]]', '', 'g') as normalized
    ), matches as (
        select p.code, p.display_name
        from sahay_twin.patients p cross join input i
        where p.date_of_birth = p_birth_date
          and (
            regexp_replace(lower(p.display_name), '[^[:alnum:]]', '', 'g') = i.normalized
            or (p.code = 'PT-1001' and p.display_name = 'Kabir Shah'
                and p.household_ref like 'DEMO-HOUSEHOLD-%'
                and i.normalized in ('kabeershah', 'kabirshaw', 'kabeershaw'))
          )
    )
    select case when count(*) = 1
        then jsonb_build_object('patient_code', min(code), 'name', min(display_name))
        else null
    end from matches;
$$;
