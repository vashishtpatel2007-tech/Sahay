-- Gmail demo selection considers only explicitly enrolled synthetic PDF revisions.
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
    select to_jsonb(m) from matches m where (select count(*) from matches)=1;
$$;
