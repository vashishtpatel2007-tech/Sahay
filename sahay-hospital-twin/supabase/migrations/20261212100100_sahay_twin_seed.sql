insert into sahay_twin.hospital values (
    'SAH-BLR', 'Sahay Demo Hospital', 'Bengaluru', 'Asia/Kolkata',
    'For scheduled visits, check in at the OPD reception. The demo hospital does not represent an operating facility.'
);

insert into sahay_twin.departments values
    ('GEN', 'SAH-BLR', 'General Medicine', 'Ground floor, OPD A', array['general medicine', 'routine follow-up']),
    ('CARD', 'SAH-BLR', 'Cardiology', 'First floor, OPD B', array['cardiology', 'cardiac appointment']),
    ('ORTH', 'SAH-BLR', 'Orthopaedics', 'First floor, OPD C', array['orthopaedics', 'orthopedics']),
    ('PAED', 'SAH-BLR', 'Paediatrics', 'Ground floor, OPD D', array['paediatrics', 'pediatrics', 'child appointment']);

insert into sahay_twin.doctors values
    ('DR-101', 'GEN', 'Dr. Ananya Rao', array['en-IN', 'hi-IN', 'kn-IN'], 20),
    ('DR-102', 'CARD', 'Dr. Vikram Menon', array['en-IN', 'hi-IN', 'ml-IN'], 30),
    ('DR-103', 'CARD', 'Dr. Meera Kulkarni', array['en-IN', 'hi-IN', 'kn-IN', 'mr-IN'], 20),
    ('DR-104', 'ORTH', 'Dr. Arjun Patel', array['en-IN', 'hi-IN', 'gu-IN'], 20),
    ('DR-105', 'PAED', 'Dr. Nandini Shetty', array['en-IN', 'kn-IN', 'ta-IN'], 20);

insert into sahay_twin.patients values
    ('PT-1001', 'Kabir Shah', date '1988-04-21', 'hi-IN', 'DEMO-HOUSEHOLD-01'),
    ('PT-1002', 'Lakshmi Hegde', date '1957-09-14', 'kn-IN', 'DEMO-HOUSEHOLD-02'),
    ('PT-1003', 'Maya Shah', date '2017-08-02', 'en-IN', 'DEMO-HOUSEHOLD-01'),
    ('PT-1004', 'Sara Joseph', date '1993-02-17', 'en-IN', 'DEMO-HOUSEHOLD-03');

-- Future clinic-local weekdays plus the days needed by the live queue and recent history.
with clock as (
    select (now() at time zone 'Asia/Kolkata')::date as today
), offsets as (
    select clock.today, clock.today + days.offset_days as on_date
      from clock cross join generate_series(-1, 42) as days(offset_days)
), roster as (
    select d.code, d.consultation_minutes, dates.on_date,
           n,
           (dates.on_date + time '09:30'
               + make_interval(mins => n * d.consultation_minutes))
               at time zone 'Asia/Kolkata' as starts_at
      from sahay_twin.doctors d cross join offsets dates cross join generate_series(0, 7) as n
     where dates.on_date <= dates.today or extract(isodow from dates.on_date) <= 5
)
insert into sahay_twin.slots
select code || '-' || to_char(on_date, 'YYYYMMDD') || '-' || n,
       code, starts_at, starts_at + make_interval(mins => consultation_minutes)
  from roster;

with clock as (
    select (now() at time zone 'Asia/Kolkata')::date as today
), fixtures as (
    select 'APT-DEMO-01' as code, 'PT-1001' as patient, 'DR-101' as doctor, today as on_date,
           0 as slot, 'checked_in' as status, now() - interval '15 min' as arrived from clock
     union all select 'APT-DEMO-02', 'PT-1004', 'DR-101', today, 1, 'checked_in',
                      now() - interval '8 min' from clock
     union all select 'APT-DEMO-03', 'PT-1002', 'DR-103', min((s.starts_at at time zone 'Asia/Kolkata')::date),
                      2, 'booked', null
       from sahay_twin.slots s cross join clock
      where s.doctor_code = 'DR-103' and (s.starts_at at time zone 'Asia/Kolkata')::date > today
     union all select 'APT-DEMO-04', 'PT-1004', 'DR-103', min((s.starts_at at time zone 'Asia/Kolkata')::date),
                      3, 'booked', null
       from sahay_twin.slots s cross join clock
      where s.doctor_code = 'DR-103' and (s.starts_at at time zone 'Asia/Kolkata')::date > today
     union all select 'APT-DEMO-05', 'PT-1003', 'DR-105', today - 1, 0, 'completed',
                      ((today - 1) + time '09:30') at time zone 'Asia/Kolkata' from clock
)
insert into sahay_twin.appointments (code, patient_code, doctor_code, slot_code, status, checked_in_at)
select code, patient, doctor, doctor || '-' || to_char(on_date, 'YYYYMMDD') || '-' || slot, status, arrived
  from fixtures;

insert into sahay_twin.reports values
    ('RPT-2001', 'PT-1001', 'Complete blood count', 'released', 1, now() - interval '1 day', now() - interval '1 day'),
    ('RPT-2002', 'PT-1002', 'Lipid profile', 'processing', 1, now() - interval '2 hours', null),
    ('RPT-2003', 'PT-1002', 'ECG report', 'released', 2, now() - interval '2 days', now() - interval '2 days'),
    ('RPT-2004', 'PT-1003', 'Paediatric lab panel', 'ordered', 1, now() - interval '1 day', null),
    ('RPT-2005', 'PT-1004', 'Vitamin D panel', 'withdrawn', 1, now() - interval '2 days', null);

insert into sahay_twin.waitlist
select 'WL-DEMO-01', 'PT-1002', 'CARD',
       (starts_at at time zone 'Asia/Kolkata')::date - 1, 'waiting'
  from sahay_twin.appointments a join sahay_twin.slots s on s.code = a.slot_code
 where a.code = 'APT-DEMO-03';
