alter table sahay_twin.patients add column version integer not null default 1,
    add column phone_e164 text check (phone_e164 is null or phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
    add column email text check (email is null or (length(email) <= 254 and email ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$')),
    add column notes_for_voice text not null default '' check (length(notes_for_voice) <= 250);
alter table sahay_twin.doctors add column version integer not null default 1;
alter table sahay_twin.departments add column version integer not null default 1;
alter table sahay_twin.slots add column version integer not null default 1,
    add column is_open boolean not null default true;
alter table sahay_twin.on_call_roster add column version integer not null default 1;
alter table sahay_twin.waitlist add column version integer not null default 1;

create table sahay_twin.staff_access (
    digest text primary key check (digest ~ '^[0-9a-f]{64}$'),
    actor text not null,
    active boolean not null default true
);
create table sahay_twin.hospital_knowledge (
    code text primary key, title text not null, body text not null,
    voice_answer text not null default '' check (length(voice_answer)<=300),
    language text not null default 'en-IN',
    effective_from date not null default current_date,
    active boolean not null default true, version integer not null default 1
);
create table sahay_twin.publication_revisions (
    revision bigint generated always as identity primary key,
    request_key uuid not null unique, actor text not null, item_ids uuid[] not null,
    published_at timestamptz not null default now()
);
create table sahay_twin.draft_changes (
    id uuid primary key default gen_random_uuid(),
    entity text not null, target text not null, base_version integer not null,
    before_values jsonb not null, patch jsonb not null, reason text not null default '',
    actor text not null, created_at timestamptz not null default now(),
    revision bigint references sahay_twin.publication_revisions(revision),
    discarded_at timestamptz
);
create unique index one_pending_staff_edit on sahay_twin.draft_changes(entity,target)
    where revision is null and discarded_at is null;
create table sahay_twin.document_uploads (
    id uuid primary key, patient_code text not null references sahay_twin.patients(code),
    file_name text not null, mime_type text not null, object_path text not null unique,
    file_hash text not null, extracted_fields jsonb not null,
    uploaded_by text not null, created_at timestamptz not null default now()
);
create table sahay_twin.document_versions (
    report_code text not null references sahay_twin.reports(code), revision integer not null,
    upload_id uuid not null unique references sahay_twin.document_uploads(id),
    summary_for_voice text not null check (length(summary_for_voice) <= 180),
    released_by text not null, publication bigint not null references sahay_twin.publication_revisions(revision),
    primary key (report_code,revision)
);
create table sahay_twin.staff_audit (
    id bigint generated always as identity primary key, actor text not null,
    action text not null, entity text not null, target text not null,
    revision bigint references sahay_twin.publication_revisions(revision),
    occurred_at timestamptz not null default now()
);
create table sahay_twin.patient_channel_permissions (
    patient_code text not null references sahay_twin.patients(code),
    channel text not null check (channel in ('email','whatsapp','sms','voice_outbound','calendar')),
    purpose text not null check (purpose in ('appointment_changed','report_ready','reminder')),
    destination text not null, verified_at timestamptz not null, granted_at timestamptz not null,
    revoked_at timestamptz, primary key (patient_code,channel,purpose)
);
create table sahay_twin.notification_jobs (
    id uuid primary key default gen_random_uuid(),
    patient_code text not null references sahay_twin.patients(code),
    channel text not null, event_type text not null, reference text not null,
    revision bigint references sahay_twin.publication_revisions(revision),
    idempotency_key text not null unique,
    status text not null default 'queued' check (status in ('queued','processing','preview','sent','delivered','failed','cancelled','completed')),
    scheduled_for timestamptz not null default now(), attempt_count integer not null default 0,
    provider_ref text, last_error text, updated_at timestamptz not null default now()
);
create index staff_notification_due on sahay_twin.notification_jobs(scheduled_for) where status='queued';
do $$
declare t text;
begin
    foreach t in array array['staff_access','hospital_knowledge','publication_revisions','draft_changes',
        'document_uploads','document_versions','staff_audit','patient_channel_permissions','notification_jobs'] loop
        execute format('alter table sahay_twin.%I enable row level security',t);
        execute format('revoke all on sahay_twin.%I from public, anon, authenticated, service_role',t);
    end loop;
end $$;
insert into storage.buckets(id,name,public) values ('sahay-patient-files','sahay-patient-files',false)
on conflict (id) do nothing;

create function public.sahay_twin_staff_authorize(p_digest text) returns text
language sql security definer stable set search_path=pg_catalog
as $$ select actor from sahay_twin.staff_access where digest=p_digest and active $$;

-- Only this mapping may select tables or fields for staff mutation.
create function sahay_twin.staff_entity(p_entity text, out relation text, out key_column text, out fields text[])
language plpgsql immutable set search_path=pg_catalog as $$
begin
    key_column := 'code';
    case p_entity
    when 'patient' then relation:='patients'; fields:=array['display_name','date_of_birth','preferred_language','phone_e164','email','notes_for_voice'];
    when 'doctor' then relation:='doctors'; fields:=array['display_name','department_code','languages','consultation_minutes'];
    when 'department' then relation:='departments'; fields:=array['name','location'];
    when 'slot' then relation:='slots'; fields:=array['starts_at','ends_at','is_open'];
    when 'oncall' then relation:='on_call_roster'; key_column:='department_code'; fields:=array['doctor_code','extension','start_local','end_local'];
    when 'knowledge' then relation:='hospital_knowledge'; fields:=array['title','body','voice_answer','language','effective_from','active'];
    when 'waitlist' then relation:='waitlist'; fields:=array['preferred_on','status'];
    else raise exception using message='invalid_staff_change';
    end case;
end $$;

create function sahay_twin.staff_current(p_entity text,p_target text,p_lock boolean default false) returns jsonb
language plpgsql set search_path=pg_catalog as $$
declare spec record; value jsonb;
begin
    if p_entity in ('report','withdraw') then
        if p_lock then
            select to_jsonb(r)||jsonb_build_object('version',r.revision) into value from sahay_twin.reports r where code=p_target for update;
        else
            select to_jsonb(r)||jsonb_build_object('version',r.revision) into value from sahay_twin.reports r where code=p_target;
        end if;
    elsif p_entity in ('swap','appointment') then
        select to_jsonb(a) into value from sahay_twin.appointments a where code=p_target;
    else
        select * into spec from sahay_twin.staff_entity(p_entity);
        execute format('select to_jsonb(r) from sahay_twin.%I r where %I=$1%s',spec.relation,spec.key_column,
                       case when p_lock then ' for update' else '' end) into value using p_target;
    end if;
    if value is null and p_entity in ('knowledge','report') then return jsonb_build_object('version',0); end if;
    return value;
end $$;

create function sahay_twin.staff_validate(p_entity text,p_target text,p_patch jsonb,p_before jsonb) returns void
language plpgsql set search_path=pg_catalog as $$
declare spec record; merged jsonb; allowed text[];
begin
    if p_before is null or coalesce(jsonb_typeof(p_patch),'null') <> 'object' or p_patch='{}'::jsonb
       or coalesce(length(p_target),0) not between 1 and 80 then
        raise exception using message='invalid_staff_change';
    end if;
    if p_entity = 'report' then
        if exists(select 1 from jsonb_object_keys(p_patch) k where k not in ('upload_id','title','summary_for_voice'))
          or coalesce(length(btrim(p_patch->>'title')),0) not between 1 and 150
          or length(coalesce(p_patch->>'summary_for_voice','')) > 180
          or not exists (select 1 from sahay_twin.document_uploads u where u.id=(p_patch->>'upload_id')::uuid
              and (p_before->>'patient_code' is null or u.patient_code=p_before->>'patient_code')
              and not exists(select 1 from sahay_twin.document_versions d where d.upload_id=u.id))
        then raise exception using message='invalid_staff_change'; end if;
        return;
    elsif p_entity = 'swap' then
        if p_patch->>'other' = p_target or not exists (select 1 from sahay_twin.appointments
             where code=p_patch->>'other' and version=(p_patch->>'other_version')::int and status='booked')
           or p_before->>'status'<>'booked' then raise exception using message='feed_conflict'; end if;
        return;
    elsif p_entity = 'appointment' then
        if not (coalesce(p_patch->>'action','') in ('move','cancel','check_in')
                and p_before->>'status'='booked'
                and (p_patch->>'action'<>'move' or exists(select 1 from sahay_twin.slots where code=p_patch->>'slot_code')))
        then raise exception using message='invalid_staff_change'; end if;
        return;
    end if;
    select * into spec from sahay_twin.staff_entity(p_entity);
    allowed := spec.fields;
    if exists(select 1 from jsonb_object_keys(p_patch) k where not(k=any(allowed))) then
        raise exception using message='invalid_staff_change';
    end if;
    merged := p_before || p_patch;
    if (p_entity in ('doctor','patient') and coalesce(length(btrim(merged->>'display_name')),0) not between 2 and 100)
        or (p_entity='patient' and ((merged->>'date_of_birth')::date > current_date
            or coalesce(merged->>'preferred_language','') not in ('en-IN','hi-IN','kn-IN','mr-IN','ml-IN','gu-IN','ta-IN')))
        or (p_entity='department' and (coalesce(length(btrim(merged->>'name')),0) not between 2 and 100 or
            coalesce(length(btrim(merged->>'location')),0) not between 2 and 160))
        or (p_entity='knowledge' and (coalesce(length(btrim(merged->>'title')),0) not between 2 and 160 or
            coalesce(length(btrim(merged->>'body')),0) not between 2 and 8000))
        or (p_entity='slot' and ((merged->>'starts_at')::timestamptz <= clock_timestamp()
              or (merged->>'ends_at')::timestamptz <= (merged->>'starts_at')::timestamptz
              or (merged->>'ends_at')::timestamptz > (merged->>'starts_at')::timestamptz + interval '8 hours'))
    then raise exception using message='invalid_staff_change'; end if;
end $$;

create function sahay_twin.staff_queue(p_patient text,p_event text,p_reference text,p_revision bigint) returns void
language sql set search_path=pg_catalog as $$
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,revision,idempotency_key)
    select p_patient,c.channel,p_event,p_reference,p_revision,
           p_revision||':'||p_patient||':'||c.channel||':'||p_event||':'||p_reference
    from sahay_twin.patient_channel_permissions c
    where c.patient_code=p_patient and c.purpose=p_event and c.revoked_at is null
    on conflict (idempotency_key) do nothing;
$$;

create function sahay_twin.staff_apply(p_change sahay_twin.draft_changes,p_revision bigint,p_actor text) returns void
language plpgsql set search_path=pg_catalog as $$
declare spec record; values_sql text; live jsonb; a sahay_twin.appointments; b sahay_twin.appointments;
        slot sahay_twin.slots; u sahay_twin.document_uploads; report_version integer;
begin
    live:=sahay_twin.staff_current(p_change.entity,p_change.target,true);
    if (live->>'version')::int is distinct from p_change.base_version then raise exception using message='feed_conflict'; end if;
    perform sahay_twin.staff_validate(p_change.entity,p_change.target,p_change.patch,live);
    if p_change.entity='report' then
        select * into strict u from sahay_twin.document_uploads where id=(p_change.patch->>'upload_id')::uuid for update;
        report_version:=p_change.base_version+1;
        insert into sahay_twin.reports(code,patient_code,title,status,revision,updated_at,released_at)
        values(p_change.target,u.patient_code,p_change.patch->>'title','released',report_version,now(),now())
        on conflict(code) do update set title=excluded.title,status=excluded.status,revision=excluded.revision,
            updated_at=excluded.updated_at,released_at=excluded.released_at;
        insert into sahay_twin.document_versions values(p_change.target,report_version,u.id,
            coalesce(p_change.patch->>'summary_for_voice',''),p_actor,p_revision);
        perform sahay_twin.staff_queue(u.patient_code,'report_ready',p_change.target,p_revision);
    elsif p_change.entity in ('swap','appointment') then
        select * into strict a from sahay_twin.appointments where code=p_change.target;
        if p_change.entity='swap' then select * into strict b from sahay_twin.appointments where code=p_change.patch->>'other'; end if;
        perform 1 from sahay_twin.slots where code in (a.slot_code,b.slot_code,p_change.patch->>'slot_code')
            order by code for update;
        perform 1 from sahay_twin.appointments where code in (a.code,b.code) order by code for update;
        if exists (select 1 from sahay_twin.appointments where
            (code=a.code and (version<>a.version or status<>'booked'))
            or (code=b.code and (version<>(p_change.patch->>'other_version')::int or status<>'booked')))
            then raise exception using message='feed_conflict'; end if;
        if p_change.entity='swap' or p_change.patch->>'action'='move' then
            if exists(select 1 from sahay_twin.slots where code in (a.slot_code,b.slot_code,p_change.patch->>'slot_code')
                   and (not is_open or starts_at<=clock_timestamp()))
                or exists(select 1 from sahay_twin.voice_holds where slot_code in (a.slot_code,b.slot_code,p_change.patch->>'slot_code')
                   and expires_at>clock_timestamp())
                then raise exception using message='feed_conflict'; end if;
        end if;
        if p_change.entity='swap' then
            -- Both rows are locked. Intermediate occupancy is invisible outside the transaction.
            update sahay_twin.appointments set status='cancelled' where code in (a.code,b.code);
            update sahay_twin.appointments set slot_code=b.slot_code,doctor_code=b.doctor_code,status='booked',
                version=version+1,updated_at=now() where code=a.code;
            update sahay_twin.appointments set slot_code=a.slot_code,doctor_code=a.doctor_code,status='booked',
                version=version+1,updated_at=now() where code=b.code;
            perform sahay_twin.staff_queue(b.patient_code,'appointment_changed',b.code,p_revision);
        elsif p_change.patch->>'action'='move' then
            select * into strict slot from sahay_twin.slots where code=p_change.patch->>'slot_code';
            update sahay_twin.appointments set slot_code=slot.code,doctor_code=slot.doctor_code,
                version=version+1,updated_at=now() where code=a.code;
        elsif p_change.patch->>'action'='cancel' then
            update sahay_twin.appointments set status='cancelled',version=version+1,updated_at=now() where code=a.code;
        else
            update sahay_twin.appointments set status='checked_in',checked_in_at=now(),version=version+1,updated_at=now() where code=a.code;
        end if;
        if p_change.patch->>'action' is distinct from 'check_in' then
            perform sahay_twin.staff_queue(a.patient_code,'appointment_changed',a.code,p_revision);
        end if;
    else
        select * into spec from sahay_twin.staff_entity(p_change.entity);
        if p_change.entity='slot' and (
           exists(select 1 from sahay_twin.appointments where slot_code=p_change.target and status<>'cancelled')
           or exists(select 1 from sahay_twin.voice_holds where slot_code=p_change.target and expires_at>clock_timestamp())
        ) then raise exception using message='feed_conflict'; end if;
        if p_change.entity='slot' and exists (
            select 1 from sahay_twin.slots s where s.code<>p_change.target and s.is_open
                and s.doctor_code=live->>'doctor_code'
                and (coalesce((p_change.patch->>'is_open')::boolean,(live->>'is_open')::boolean))
                and s.starts_at < ((live||p_change.patch)->>'ends_at')::timestamptz
                and s.ends_at > ((live||p_change.patch)->>'starts_at')::timestamptz
        ) then raise exception using message='feed_conflict'; end if;
        if p_change.entity='knowledge' and p_change.base_version=0 then
            insert into sahay_twin.hospital_knowledge(code,title,body,voice_answer,language,effective_from,active)
            values(p_change.target,p_change.patch->>'title',p_change.patch->>'body',
                coalesce(p_change.patch->>'voice_answer',''),coalesce(p_change.patch->>'language','en-IN'),coalesce((p_change.patch->>'effective_from')::date,current_date),coalesce((p_change.patch->>'active')::boolean,true));
        else
            select string_agg(format('%1$I = updated.%1$I',k),', ') into values_sql
            from jsonb_object_keys(p_change.patch) k;
            execute format('update sahay_twin.%1$I r set %2$s, version=r.version+1
                from jsonb_populate_record(null::sahay_twin.%1$I,$1) updated where r.%3$I=$2',
                spec.relation,values_sql,spec.key_column) using p_change.patch,p_change.target;
        end if;
    end if;
    insert into sahay_twin.staff_audit(actor,action,entity,target,revision)
    values(p_actor,'publish',p_change.entity,p_change.target,p_revision);
end $$;

create function public.sahay_twin_staff_action(p_operation text,p_body jsonb,p_actor text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare d sahay_twin.draft_changes; before_row jsonb; rev sahay_twin.publication_revisions;
        ids uuid[]; label text:=p_body->>'entity'; target_id text:=p_body->>'target';
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;
    if p_operation='overview' then
        return jsonb_build_object('revision',coalesce((select max(revision) from sahay_twin.publication_revisions),0),
            'drafts',coalesce((select jsonb_agg(to_jsonb(draft) order by created_at) from sahay_twin.draft_changes draft
                 where revision is null and discarded_at is null),'[]'),
            'knowledge',coalesce((select jsonb_agg(to_jsonb(k) order by title) from sahay_twin.hospital_knowledge k),'[]'),
            'notifications',coalesce((select jsonb_agg(to_jsonb(j)) from
                (select id,patient_code,event_type,channel,reference,status,attempt_count,scheduled_for,updated_at
                 from sahay_twin.notification_jobs order by scheduled_for desc limit 60) j),'[]'));
    elsif p_operation='record' then
        before_row:=sahay_twin.staff_current(label,target_id);
        if before_row is null then raise exception using message='invalid_staff_change'; end if;
        if label='patient' then
            before_row:=before_row || jsonb_build_object('reports',coalesce((
                select jsonb_agg(jsonb_build_object('code',r.code,'title',r.title,'status',r.status,'revision',r.revision,
                    'has_file',v.upload_id is not null,'summary_for_voice',coalesce(v.summary_for_voice,'')) order by r.updated_at desc)
                from sahay_twin.reports r left join sahay_twin.document_versions v on v.report_code=r.code and v.revision=r.revision
                where r.patient_code=target_id),'[]'));
        end if;
        return before_row;
    elsif p_operation='stage' then
        before_row:=sahay_twin.staff_current(label,target_id);
        if (before_row->>'version')::int is distinct from (p_body->>'base_version')::int
            then raise exception using message='feed_conflict'; end if;
        perform sahay_twin.staff_validate(label,target_id,p_body->'patch',before_row);
        insert into sahay_twin.draft_changes(entity,target,base_version,before_values,patch,reason,actor)
        values(label,target_id,(before_row->>'version')::int,before_row,p_body->'patch',left(coalesce(p_body->>'reason',''),240),p_actor)
        returning * into d;
        return to_jsonb(d);
    elsif p_operation='discard' then
        update sahay_twin.draft_changes set discarded_at=now()
            where id=(p_body->>'id')::uuid and revision is null and discarded_at is null returning * into d;
        if not found then raise exception using message='feed_conflict'; end if;
        return jsonb_build_object('discarded',true);
    elsif p_operation='upload' then
        insert into sahay_twin.document_uploads(id,patient_code,file_name,mime_type,object_path,file_hash,extracted_fields,uploaded_by)
        values((p_body->>'id')::uuid,p_body->>'patient_code',p_body->>'file_name',p_body->>'mime_type',
            p_body->>'object_path',p_body->>'file_hash',coalesce(p_body->'fields','{}'),p_actor);
        return jsonb_build_object('id',p_body->>'id','fields',p_body->'fields');
    elsif p_operation in ('read_upload','read_report') then
        if p_operation='read_upload' then
            select jsonb_build_object('object_path',u.object_path,'file_name',u.file_name,'mime_type',u.mime_type)
              into before_row from sahay_twin.document_uploads u where u.id=(p_body->>'id')::uuid;
        else
            select jsonb_build_object('object_path',u.object_path,'file_name',u.file_name,'mime_type',u.mime_type)
              into before_row from sahay_twin.reports r join sahay_twin.document_versions v
              on v.report_code=r.code and v.revision=r.revision
              join sahay_twin.document_uploads u on u.id=v.upload_id
              where r.code=target_id and r.status='released';
        end if;
        if before_row is null then raise exception using message='document_unavailable'; end if;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
           values(p_actor,'read_document','report',coalesce(target_id,p_body->>'id'));
        return before_row;
    elsif p_operation='withdraw' then
        update sahay_twin.reports set status='withdrawn',revision=revision+1,released_at=null,updated_at=now()
            where code=target_id and status='released' and revision=(p_body->>'base_version')::int;
        if not found then raise exception using message='feed_conflict'; end if;
        update sahay_twin.notification_jobs set status='cancelled',updated_at=now()
            where reference=target_id and status='queued' and event_type='report_ready';
        insert into sahay_twin.staff_audit(actor,action,entity,target) values(p_actor,'withdraw','report',target_id);
        return jsonb_build_object('withdrawn',true);
    elsif p_operation='publish' then
        perform pg_advisory_xact_lock(71003825);
        select array_agg(value::uuid order by value::uuid) into ids from jsonb_array_elements_text(p_body->'ids');
        if coalesce(cardinality(ids),0) not between 1 and 100 then raise exception using message='invalid_staff_change'; end if;
        select * into rev from sahay_twin.publication_revisions where request_key=(p_body->>'request_key')::uuid;
        if found then
            if rev.item_ids<>ids or rev.actor<>p_actor then raise exception using message='feed_conflict'; end if;
            return to_jsonb(rev);
        end if;
        insert into sahay_twin.publication_revisions(request_key,actor,item_ids)
        values((p_body->>'request_key')::uuid,p_actor,ids) returning * into rev;
        foreach target_id in array ids::text[] loop
            select * into d from sahay_twin.draft_changes where id=target_id::uuid and revision is null
                and discarded_at is null for update;
            if not found then raise exception using message='feed_conflict'; end if;
            perform sahay_twin.staff_apply(d,rev.revision,p_actor);
            update sahay_twin.draft_changes set revision=rev.revision where id=d.id;
        end loop;
        return to_jsonb(rev);
    end if;
    raise exception using message='invalid_staff_change';
end $$;

create function public.sahay_twin_search_knowledge(p_query text,p_language text default 'en-IN') returns jsonb
language sql stable security definer set search_path=pg_catalog as $$
    with query as (
      select string_agg(quote_literal(term),' | ')::tsquery as match
      from unnest(tsvector_to_array(to_tsvector('simple',left(p_query,160)))) term
      where length(term)>2 and term not in ('clinic','hospital','tell','can','does','get','how','the','this','what','when','where','which','who','with','would','your','please','sahay','policy','know','about','need','rules','guidance','please','for','you','are','पर','क्या','कैसे','बताइए')
    )
    select coalesce(jsonb_agg(to_jsonb(k)), '[]'::jsonb)
    from (select code,title,left(body,1000) as excerpt,voice_answer,version,effective_from
          from sahay_twin.hospital_knowledge cross join query
          where active and effective_from <= (now() at time zone 'Asia/Kolkata')::date
            and (language=p_language or language='en-IN')
            and to_tsvector('simple',title||' '||body) @@ query.match
          order by (language=p_language) desc, ts_rank(to_tsvector('simple',title||' '||body),query.match) desc, code limit 2) k
$$;
create index knowledge_text_search on sahay_twin.hospital_knowledge using gin(to_tsvector('simple',title||' '||body)) where active;

create function public.sahay_twin_voice_journey(p_patient text) returns jsonb
language sql stable security definer set search_path=pg_catalog as $$
    select jsonb_build_object('preferred_language',p.preferred_language,'note',nullif(p.notes_for_voice,''),
       'reports',coalesce((select jsonb_agg(to_jsonb(r)) from
           (select r.code,r.title,r.released_at::date as released_on, v.upload_id is not null as has_file
            from sahay_twin.reports r left join sahay_twin.document_versions v on r.code=v.report_code and r.revision=v.revision
            where r.patient_code=p.code and r.status='released' order by r.released_at desc limit 2) r),'[]'))
    from sahay_twin.patients p where p.code=p_patient
$$;

revoke all on function public.sahay_twin_staff_authorize(text), public.sahay_twin_staff_action(text,jsonb,text),
    public.sahay_twin_search_knowledge(text,text), public.sahay_twin_voice_journey(text)
    from public, anon, authenticated, service_role;
grant execute on function public.sahay_twin_staff_authorize(text), public.sahay_twin_staff_action(text,jsonb,text),
    public.sahay_twin_search_knowledge(text,text), public.sahay_twin_voice_journey(text) to service_role;

-- Closing a slot must take effect in availability and at the hold boundary.
create function sahay_twin.guard_open_slot() returns trigger
language plpgsql set search_path=pg_catalog as $$
begin
    perform 1 from sahay_twin.slots where code=new.slot_code and is_open for update;
    if not found then raise exception using errcode='23505',message='slot_unavailable'; end if;
    return new;
end $$;
create trigger guard_open_voice_slot before insert or update on sahay_twin.voice_holds
    for each row execute function sahay_twin.guard_open_slot();

create or replace function public.sahay_twin_availability(
    p_day date default null, p_department text default null,
    p_doctor text default null, p_limit integer default 6
)
returns jsonb
language sql stable security definer set search_path = pg_catalog
as $$
    select jsonb_build_object(
        'timezone', 'Asia/Kolkata',
        'slots', coalesce(jsonb_agg(to_jsonb(options) order by starts_at, slot_code), '[]'::jsonb)
    )
    from (
        select s.code as slot_code, d.code as doctor_code, d.display_name as doctor,
               dept.name as department, dept.location, s.starts_at, s.ends_at
          from sahay_twin.slots s
          join sahay_twin.doctors d on d.code = s.doctor_code
          join sahay_twin.departments dept on dept.code = d.department_code
         where s.is_open and s.starts_at > now()
           and (p_day is null or (s.starts_at at time zone 'Asia/Kolkata')::date = p_day)
           and (p_department is null or dept.code = upper(p_department))
           and (p_doctor is null or d.code = upper(p_doctor))
           and not exists (
               select 1 from sahay_twin.voice_holds h
                where h.slot_code = s.code and h.expires_at > now()
           )
           and not exists (
               select 1 from sahay_twin.appointments a
                where a.slot_code = s.code and a.status <> 'cancelled'
           )
         order by s.starts_at, s.code
         limit greatest(1, least(coalesce(p_limit, 6), 20))
    ) options;
$$;
create or replace function public.sahay_twin_voice_opd_hours(p_day date default null, p_department text default null)
returns jsonb
language sql stable security definer set search_path=pg_catalog
as $$
with requested as (
    select coalesce(p_day, (now() at time zone 'Asia/Kolkata')::date) as day
)
select jsonb_build_object(
    'day', r.day,
    'department', min(dep.name) filter (where p_department is not null),
    'starts_at', min(s.starts_at),
    'ends_at', max(s.ends_at)
)
from requested r
left join sahay_twin.departments dep on p_department is null or lower(dep.name) = lower(p_department)
left join sahay_twin.doctors d on d.department_code = dep.code
left join sahay_twin.slots s on s.doctor_code = d.code and s.is_open
    and s.starts_at >= (r.day::timestamp at time zone 'Asia/Kolkata')
    and s.starts_at < ((r.day + 1)::timestamp at time zone 'Asia/Kolkata')
group by r.day;
$$;


create or replace function public.sahay_twin_supervisor_snapshot(p_day date default null)
returns jsonb
language sql stable security definer set search_path=pg_catalog
as $$
with clock as (
    select (now() at time zone 'Asia/Kolkata')::date as today,
           coalesce(p_day,(now() at time zone 'Asia/Kolkata')::date) as chosen
), visits as (
    select a.code,a.status,a.patient_code,p.display_name as patient,d.display_name as doctor,
           dept.name as department,dept.location,s.starts_at,s.ends_at
    from sahay_twin.appointments a join sahay_twin.patients p on p.code=a.patient_code
    join sahay_twin.slots s on s.code=a.slot_code join sahay_twin.doctors d on d.code=s.doctor_code
    join sahay_twin.departments dept on dept.code=d.department_code cross join clock
    where s.starts_at >= (chosen::timestamp at time zone 'Asia/Kolkata')
      and s.starts_at < ((chosen+7)::timestamp at time zone 'Asia/Kolkata')
), schedule as (
    select s.code as slot_code,d.code as doctor_code,d.display_name as doctor,dept.name as department,
           dept.location,s.starts_at,s.ends_at,
           case
             when a.code is not null then a.status
             when h.expires_at > now() then 'held'
             when s.starts_at <= now() then 'elapsed'
             when not s.is_open then 'blocked'
             else 'available'
           end as status,
           a.code as appointment_code
    from sahay_twin.slots s join sahay_twin.doctors d on d.code=s.doctor_code
    join sahay_twin.departments dept on dept.code=d.department_code
    left join sahay_twin.appointments a on a.slot_code=s.code and a.status <> 'cancelled'
    left join sahay_twin.voice_holds h on h.slot_code=s.code
    cross join clock
    where s.starts_at >= (chosen::timestamp at time zone 'Asia/Kolkata')
      and s.starts_at < ((chosen+1)::timestamp at time zone 'Asia/Kolkata')
), queue as (
    select a.code,p.display_name as patient,a.patient_code,d.display_name as doctor,
           a.checked_in_at,row_number() over(partition by d.code order by a.checked_in_at,a.code) as position
    from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
    join sahay_twin.patients p on p.code=a.patient_code join sahay_twin.doctors d on d.code=a.doctor_code cross join clock
    where a.status='checked_in' and (s.starts_at at time zone 'Asia/Kolkata')::date=today
), patients as (
    select p.code,p.display_name,p.preferred_language,
           (select count(*) from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
            where a.patient_code=p.code and a.status='booked' and s.starts_at>now()) as upcoming_visits,
           (select count(*) from sahay_twin.reports r where r.patient_code=p.code and r.status='released') as released_reports
    from sahay_twin.patients p
), on_call as (
    select r.department_code,r.extension,d.display_name as doctor,dept.name as department,r.start_local,r.end_local
    from sahay_twin.on_call_roster r join sahay_twin.doctors d on d.code=r.doctor_code
    join sahay_twin.departments dept on dept.code=r.department_code
), waiting as (
    select w.code,p.display_name as patient,d.name as department,w.preferred_on,w.status
    from sahay_twin.waitlist w join sahay_twin.patients p on p.code=w.patient_code
    join sahay_twin.departments d on d.code=w.department_code
    where w.status<>'closed'
), recent_calls as (
    select call_id,phase,priority,intent,summary_code,started_at,updated_at,ended_at,acknowledged
    from sahay_twin.supervisor_calls order by started_at desc limit 60
), outcomes as (
    select count(*) as total, count(*) filter(where outcome='booked') as booked,
           count(*) filter(where outcome='escalated') as escalated,
           count(*) filter(where outcome='abandoned') as abandoned,
           coalesce(sum(tool_success),0) as tool_success,coalesce(sum(tool_total),0) as tool_total
    from sahay_twin.voice_call_metrics cross join clock
    where received_at >= (today::timestamp at time zone 'Asia/Kolkata')
)
select jsonb_build_object(
    'as_of',now(),'today',today,'day',chosen,'directory',public.sahay_twin_directory() || jsonb_build_object('departments',
          (select coalesce(jsonb_agg(jsonb_build_object('code',code,'name',name,'location',location) order by name),'[]')
           from sahay_twin.departments)),
    'visits',(select coalesce(jsonb_agg(to_jsonb(visits) order by starts_at,code),'[]') from visits),
    'schedule',(select coalesce(jsonb_agg(to_jsonb(schedule) order by starts_at,doctor),'[]') from schedule),
    'patients',(select coalesce(jsonb_agg(to_jsonb(patients) order by display_name),'[]') from patients),
    'queue',(select coalesce(jsonb_agg(to_jsonb(queue) order by doctor,position),'[]') from queue),
    'on_call',(select coalesce(jsonb_agg(to_jsonb(on_call) order by department),'[]') from on_call),
    'waitlist',(select coalesce(jsonb_agg(to_jsonb(waiting) order by preferred_on,code),'[]') from waiting),
    'calls',(select coalesce(jsonb_agg(to_jsonb(recent_calls) order by started_at desc),'[]') from recent_calls),
    'outcomes',(select to_jsonb(outcomes) from outcomes)
) from clock;
$$;
