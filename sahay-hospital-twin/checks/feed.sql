-- Run after all migrations in a scratch/demo database. Fixtures are rolled back.
begin;
do $$
declare
    actor constant text := 'feed-smoke-only';
    p constant text := 'PT-FEED-SMOKE';
    q constant text := 'PT-FEED-SMOKE-2';
    first_slot text; second_slot text; third_slot text;
    doctor text; other_doctor text;
    draft jsonb; receipt jsonb; observed jsonb;
    slot_hold uuid;
    request_key uuid := gen_random_uuid();
    hold_request uuid := gen_random_uuid();
    upload_id uuid := gen_random_uuid();
    report_request text;
begin
    insert into sahay_twin.staff_access values(repeat('b',64),actor,true);
    insert into sahay_twin.patients(code,display_name,date_of_birth,preferred_language,household_ref)
      values(p,'Synthetic Journey Patient','1990-03-01','en-IN','DEMO-HOUSEHOLD-FEED-SMOKE'),(q,'Synthetic Journey Two','1990-03-02','en-IN','SMOKE');
    select code,doctor_code into strict first_slot,doctor from sahay_twin.slots
        where starts_at>now() and is_open order by starts_at,code limit 1;
    select code,doctor_code into strict second_slot,other_doctor from sahay_twin.slots
        where starts_at>now() and is_open and code<>first_slot order by starts_at,code limit 1;
    select code into strict third_slot from sahay_twin.slots
        where starts_at>now() and is_open and code not in (first_slot,second_slot) order by starts_at,code limit 1;
    draft:=public.sahay_twin_staff_action('stage',jsonb_build_object('entity','patient','target',p,'base_version',1,
        'patch',jsonb_build_object('preferred_language','hi-IN')),actor);
    assert (select preferred_language='en-IN' from sahay_twin.patients where code=p);
    receipt:=public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
        'request_key',request_key),actor);
    assert receipt=public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
        'request_key',request_key),actor);
    assert (select preferred_language='hi-IN' and version=2 from sahay_twin.patients where code=p);
    begin
        perform public.sahay_twin_staff_action('stage',jsonb_build_object('entity','patient','target',p,'base_version',1,
            'patch',jsonb_build_object('preferred_language','kn-IN')),actor);
        raise exception 'stale edit accepted';
    exception when others then if sqlerrm<>'feed_conflict' then raise; end if;
    end;

    slot_hold := (public.sahay_twin_voice_hold(third_slot,hold_request)->>'hold_id')::uuid;
    draft:=public.sahay_twin_staff_action('stage',jsonb_build_object('entity','slot','target',third_slot,'base_version',1,
        'patch',jsonb_build_object('is_open',false)),actor);
    begin
        perform public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
            'request_key',gen_random_uuid()),actor);
        raise exception 'closed held slot';
    exception when others then if sqlerrm<>'feed_conflict' then raise; end if;
    end;
    assert exists(select 1 from sahay_twin.voice_holds where hold_id=slot_hold);
    assert (select is_open from sahay_twin.slots where code=third_slot);
    perform public.sahay_twin_staff_action('discard',jsonb_build_object('id',draft->>'id'),actor);

    insert into sahay_twin.appointments(code,patient_code,doctor_code,slot_code,status)
        values('APT-FEED-SMOKE-A',p,doctor,first_slot,'booked'),('APT-FEED-SMOKE-B',q,other_doctor,second_slot,'booked');
    insert into sahay_twin.patient_channel_permissions
        values(p,'email','appointment_changed','feed@example.invalid',now(),now(),null);
    perform public.sahay_twin_staff_demo_notifications('demo_preference',
      jsonb_build_object('patient_code',p,'channel','calendar','enabled',true),actor);
    draft:=public.sahay_twin_staff_action('stage',jsonb_build_object('entity','swap','target','APT-FEED-SMOKE-A','base_version',1,
        'patch',jsonb_build_object('other','APT-FEED-SMOKE-B','other_version',1)),actor);
    perform public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
        'request_key',gen_random_uuid()),actor);
    assert (select slot_code=second_slot and doctor_code=other_doctor and version=2 from sahay_twin.appointments where code='APT-FEED-SMOKE-A');
    assert (select slot_code=first_slot and doctor_code=doctor and version=2 from sahay_twin.appointments where code='APT-FEED-SMOKE-B');
    assert (select count(*)=2 from sahay_twin.notification_jobs where patient_code=p);
    assert not exists(select 1 from sahay_twin.notification_jobs where patient_code=q);
    assert jsonb_array_length(public.sahay_twin_staff_demo_notifications('run_demo_previews','{}',actor)->'processed')=1;
    assert (select status='queued' from sahay_twin.notification_jobs where patient_code=p and channel='email');
    assert exists(select 1 from sahay_twin.notification_previews preview join sahay_twin.notification_jobs j on j.id=preview.job_id
        join sahay_twin.doctors d on d.code=other_doctor
        where j.patient_code=p and j.channel='calendar' and j.status='preview'
          and preview.content like 'Your appointment with '||d.display_name||'% IST.');
    perform public.sahay_twin_staff_demo_notifications('demo_preference',
      jsonb_build_object('patient_code',p,'channel','whatsapp','enabled',true),actor);
    begin
        perform public.sahay_twin_staff_demo_notifications('demo_preference',
          jsonb_build_object('patient_code',q,'channel','whatsapp','enabled',true),actor);
        raise exception 'enabled demo previews for an ineligible patient';
    exception when others then if sqlerrm<>'invalid_staff_change' then raise; end if;
    end;

    perform public.sahay_twin_staff_action('upload',jsonb_build_object('id',upload_id,'patient_code',p,'file_name','synthetic.pdf',
        'mime_type','application/pdf','object_path',p||'/'||upload_id,'file_hash',repeat('c',64),'fields','{}'::jsonb),actor);
    assert jsonb_array_length(public.sahay_twin_staff_pending_uploads(p,actor))=1;
    assert jsonb_array_length(public.sahay_twin_staff_pending_uploads(q,actor))=0;
    draft:=public.sahay_twin_staff_action('stage',jsonb_build_object('entity','report','target','RPT-FEED-SMOKE','base_version',0,
        'patch', jsonb_build_object('upload_id',upload_id,'title','Synthetic report','summary_for_voice','Your report is ready.')),actor);
    assert jsonb_array_length(public.sahay_twin_voice_journey(p)->'reports')=0;
    perform public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
        'request_key',gen_random_uuid()),actor);
    assert jsonb_array_length(public.sahay_twin_voice_journey(p)->'reports')=1;
    assert jsonb_array_length(public.sahay_twin_voice_journey(q)->'reports')=0;
    assert jsonb_array_length(public.sahay_twin_staff_pending_uploads(p,actor))=0;
    assert jsonb_array_length(public.sahay_twin_staff_demo_notifications('run_demo_previews','{}',actor)->'processed')=1;
    assert jsonb_array_length(public.sahay_twin_staff_demo_notifications('run_demo_previews','{}',actor)->'processed')=0;
    assert exists(select 1 from sahay_twin.notification_previews preview join sahay_twin.notification_jobs j on j.id=preview.job_id
        where j.patient_code=p and j.channel='whatsapp' and j.status='preview' and preview.content like 'A document is available%');
    observed:=public.sahay_twin_staff_action('read_report','{"target":"RPT-FEED-SMOKE"}',actor);
    assert observed->>'file_name'='synthetic.pdf';
    observed:=public.sahay_twin_voice_request_report(p,'blood');
    report_request:=observed->>'reference';
    assert observed=public.sahay_twin_voice_request_report(p,'blood');
    update sahay_twin.reports set title='Complete blood count' where code='RPT-FEED-SMOKE';
    update sahay_twin.patients set email='report@example.invalid' where code=p;
    assert public.sahay_twin_gmail_demo_claim(report_request)->>'email_status'='not_demo';
    insert into sahay_twin.gmail_demo_reports values('RPT-FEED-SMOKE',1,repeat('c',64));
    assert public.sahay_twin_gmail_demo_available(p);
    assert public.sahay_twin_gmail_demo_claim(report_request)->>'email_status'='review';
    assert public.sahay_twin_report_email_claim(report_request,repeat('1',64))->>'email_status'='review';
    perform public.sahay_twin_staff_report_email(actor,p,'report@example.invalid',true);
    observed:=public.sahay_twin_gmail_demo_claim(report_request);
    assert observed->>'email_status'='attach' and observed->>'destination'='report@example.invalid';
    assert public.sahay_twin_gmail_demo_claim(report_request)->>'email_status'='review';
    perform public.sahay_twin_gmail_demo_finish((observed->>'job_id')::uuid,'accepted','gmail-test-receipt');
    assert public.sahay_twin_gmail_demo_claim(report_request)->>'email_status'='already_attachment_accepted';
    observed:=public.sahay_twin_report_email_claim(report_request,repeat('1',64));
    assert observed->>'email_status'='send' and observed->>'destination'='report@example.invalid';
    assert public.sahay_twin_report_email_claim(report_request,repeat('2',64))->>'email_status'='review';
    perform public.sahay_twin_report_email_finish(repeat('1',64),'accepted','test-provider-receipt');
    assert public.sahay_twin_report_email_claim(report_request,repeat('2',64))->>'email_status'='already_accepted';
    assert public.sahay_twin_report_pickup(repeat('1',64),false)->>'file_name'='synthetic.pdf';
    update sahay_twin.patients set email='other@example.invalid' where code=p;
    assert public.sahay_twin_gmail_demo_claim(report_request)->>'email_status'='review';
    begin
        perform public.sahay_twin_report_pickup(repeat('1',64),false);
        raise exception 'address change did not revoke email pickup';
    exception when others then if sqlerrm<>'document_unavailable' then raise; end if;
    end;
    begin
        perform public.sahay_twin_staff_issue_report_pickup(actor,
            public.sahay_twin_voice_request_report(q,'blood')->>'reference','RPT-FEED-SMOKE',repeat('d',64));
        raise exception 'cross-patient pickup allowed';
    exception when others then if sqlerrm<>'document_unavailable' then raise; end if;
    end;
    perform public.sahay_twin_staff_issue_report_pickup(actor,report_request,'RPT-FEED-SMOKE',repeat('e',64));
    assert public.sahay_twin_report_pickup(repeat('e',64),false)->>'file_name'='synthetic.pdf';
    perform public.sahay_twin_report_pickup(repeat('e',64),true);
    begin
        perform public.sahay_twin_report_pickup(repeat('e',64),true);
        raise exception 'pickup code reused';
    exception when others then if sqlerrm<>'document_unavailable' then raise; end if;
    end;
    perform public.sahay_twin_staff_issue_report_pickup(actor,report_request,'RPT-FEED-SMOKE',repeat('f',64));
    perform public.sahay_twin_staff_action('withdraw','{"target":"RPT-FEED-SMOKE","base_version":1}',actor);
    assert not public.sahay_twin_gmail_demo_available(p);
    assert jsonb_array_length(public.sahay_twin_voice_journey(p)->'reports')=0;
    begin
        perform public.sahay_twin_report_pickup(repeat('f',64),false);
        raise exception 'withdrawn pickup code accepted';
    exception when others then if sqlerrm<>'document_unavailable' then raise; end if;
    end;
    begin
        perform public.sahay_twin_staff_action('read_report','{"target":"RPT-FEED-SMOKE"}',actor);
        raise exception 'withdrawn report served';
    exception when others then if sqlerrm<>'document_unavailable' then raise; end if;
    end;

    draft:=public.sahay_twin_staff_action('stage','{"entity":"knowledge","target":"KB-SMOKE","base_version":0,"patch":{"title":"Visiting policy","body":"The visiting area is on the first floor.","voice_answer":"The visiting area is on the first floor.","language":"en-IN","active":true}}',actor);
    assert jsonb_array_length(public.sahay_twin_search_knowledge('What are your visiting rules?'))=0;
    perform public.sahay_twin_staff_action('publish',jsonb_build_object('ids',jsonb_build_array(draft->>'id'),
        'request_key',gen_random_uuid()),actor);
    assert public.sahay_twin_search_knowledge('What are your visiting rules?')->0->>'voice_answer'='The visiting area is on the first floor.';
end $$;
rollback;
