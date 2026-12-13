insert into storage.buckets (id, name, public, file_size_limit)
values ('sahay-hospital-data', 'sahay-hospital-data', false, 4194304);

create table sahay_twin.hospital_sources (
    id uuid primary key,
    file_name text not null check (length(file_name) between 1 and 150),
    mime_type text not null,
    title text not null check (length(btrim(title)) between 2 and 160),
    language text not null check (language in ('en-IN','hi-IN','kn-IN','mr-IN','ml-IN','gu-IN','ta-IN')),
    extracted_text text not null check (length(extracted_text) <= 100000),
    published_text text not null default '' check (length(published_text) <= 100000),
    uploaded_by text not null,
    version integer not null default 1,
    created_at timestamptz not null default now(),
    published_at timestamptz
);
alter table sahay_twin.hospital_sources enable row level security;

create table sahay_twin.hospital_passages (
    source_id uuid not null references sahay_twin.hospital_sources(id) on delete cascade,
    position integer not null,
    body text not null,
    terms tsvector generated always as (to_tsvector('simple'::regconfig, body)) stored,
    primary key (source_id, position)
);
alter table sahay_twin.hospital_passages enable row level security;
create index hospital_passage_terms on sahay_twin.hospital_passages using gin(terms);
revoke all on sahay_twin.hospital_sources, sahay_twin.hospital_passages from public, anon, authenticated;

create function public.sahay_twin_staff_hospital_data(p_operation text,p_body jsonb,p_actor text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare doc sahay_twin.hospital_sources;
begin
    if not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active) then
        raise exception using message='verification_required';
    end if;
    if p_operation='knowledge_list' then
        return coalesce((select jsonb_agg(to_jsonb(d) order by d.created_at desc)
            from (select id,title,file_name,language,version,created_at,published_at from sahay_twin.hospital_sources
                  order by created_at desc limit 250) d),'[]'::jsonb);
    elsif p_operation='knowledge_upload' then
        insert into sahay_twin.hospital_sources(id,file_name,mime_type,title,language,extracted_text,uploaded_by)
        values((p_body->>'id')::uuid,p_body->>'file_name',p_body->>'mime_type',p_body->>'title',p_body->>'language',
               p_body->>'text',p_actor) returning * into doc;
    else
        select * into doc from sahay_twin.hospital_sources where id=(p_body->>'id')::uuid for update;
        if not found then raise exception using message='document_unavailable'; end if;
        if p_operation='knowledge_read' then
            return jsonb_build_object('id',doc.id,'file_name',doc.file_name,'mime_type',doc.mime_type);
        elsif p_operation='knowledge_detail' then
            return to_jsonb(doc)-'uploaded_by';
        end if;
        if doc.version is distinct from (p_body->>'version')::int then
            raise exception using message='feed_conflict';
        end if;
        if p_operation='knowledge_publish' then
            if p_body->>'confirmed' is distinct from 'true'
                or coalesce(length(btrim(p_body->>'text')),0) not between 10 and 100000 then
                raise exception using message='invalid_staff_change';
            end if;
            update sahay_twin.hospital_sources
                set title=p_body->>'title',language=p_body->>'language',published_text=btrim(p_body->>'text'),
                    published_at=now(),version=version+1
                where id=doc.id returning * into doc;
            delete from sahay_twin.hospital_passages where source_id=doc.id;
            insert into sahay_twin.hospital_passages(source_id,position,body)
            select doc.id, i::int, btrim(line)
            from regexp_split_to_table(doc.published_text, E'[\r\n]+|(?<=[.!?।]) +') with ordinality p(line,i)
            where length(btrim(line)) between 10 and 280;
            if not found then raise exception using message='invalid_staff_change'; end if;
        elsif p_operation='knowledge_unpublish' then
            update sahay_twin.hospital_sources set published_at=null,version=version+1
                where id=doc.id returning * into doc;
            delete from sahay_twin.hospital_passages where source_id=doc.id;
        else
            raise exception using message='invalid_staff_change';
        end if;
    end if;
    insert into sahay_twin.staff_audit(actor,action,entity,target)
    values(p_actor,p_operation,'hospital_source',doc.id::text);
    return to_jsonb(doc)-'uploaded_by';
end $$;

create function public.sahay_twin_find_hospital_passages(p_query text,p_language text default 'en-IN') returns jsonb
language sql stable security definer set search_path=pg_catalog as $$
    with terms as (
        select distinct term from unnest(tsvector_to_array(to_tsvector('simple',left(p_query,320)))) term
        where length(term)>1
            and term not in ('am','an','are','at','be','by','can','clinic','could','do','does','find','for','from','get','have','hospital',
               'how','in','is','it','know','me','my','of','on','or','our','please','sahay','tell','the','there','this',
               'to','want','was','we','what','when','where','which','who','will','with','would','you','your')
    ), query as (
        select string_agg(quote_literal(term),' | ')::tsquery as match, count(*) as total from terms
    ), matches as (
        select s.id::text as code,s.title,s.version,p.position,p.body as excerpt,
               (select count(*) from terms where term=any(tsvector_to_array(p.terms))) as hits, q.total
        from sahay_twin.hospital_passages p join sahay_twin.hospital_sources s on s.id=p.source_id
        cross join query q
        where s.published_at is not null and s.language=p_language and p.terms @@ q.match
    )
    select coalesce(jsonb_agg(to_jsonb(m) order by hits desc,code,position),'[]'::jsonb)
    from (select * from matches where hits >= greatest(1,ceil(total*0.60))
          order by hits desc,code,position limit 5) m
$$;

revoke all on function public.sahay_twin_staff_hospital_data(text,jsonb,text),
    public.sahay_twin_find_hospital_passages(text,text) from public, anon, authenticated;
grant execute on function public.sahay_twin_staff_hospital_data(text,jsonb,text),
    public.sahay_twin_find_hospital_passages(text,text) to service_role;
