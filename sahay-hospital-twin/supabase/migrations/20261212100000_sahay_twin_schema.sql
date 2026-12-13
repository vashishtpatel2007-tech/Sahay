-- Sahay demo. All records describe a fictional hospital.
create schema sahay_twin;
revoke all on schema sahay_twin from public, anon, authenticated, service_role;

create table sahay_twin.hospital (
    code text primary key,
    name text not null,
    city text not null,
    timezone text not null,
    patient_instructions text not null
);

create table sahay_twin.departments (
    code text primary key,
    hospital_code text not null references sahay_twin.hospital(code),
    name text not null unique,
    location text not null,
    topics text[] not null check (cardinality(topics) > 0)
);

create table sahay_twin.doctors (
    code text primary key,
    department_code text not null references sahay_twin.departments(code),
    display_name text not null,
    languages text[] not null check (cardinality(languages) > 0),
    consultation_minutes integer not null check (consultation_minutes between 5 and 90)
);

create table sahay_twin.patients (
    code text primary key,
    display_name text not null,
    date_of_birth date not null,
    preferred_language text not null,
    household_ref text not null
);

comment on column sahay_twin.patients.household_ref is
    'Synthetic shared-contact reference. It cannot receive calls or messages.';

create table sahay_twin.slots (
    code text primary key,
    doctor_code text not null references sahay_twin.doctors(code),
    starts_at timestamptz not null,
    ends_at timestamptz not null,
    check (ends_at > starts_at),
    unique (doctor_code, starts_at),
    unique (code, doctor_code)
);
create index on sahay_twin.slots (starts_at);

create table sahay_twin.appointments (
    code text primary key,
    patient_code text not null references sahay_twin.patients(code),
    doctor_code text not null references sahay_twin.doctors(code),
    slot_code text not null,
    status text not null check (status in ('booked', 'checked_in', 'consulting', 'completed', 'cancelled')),
    version integer not null default 1 check (version > 0),
    checked_in_at timestamptz,
    updated_at timestamptz not null default now(),
    foreign key (slot_code, doctor_code) references sahay_twin.slots(code, doctor_code),
    check (status <> 'checked_in' or checked_in_at is not null)
);

-- Keep cancelled visits for continuity. They no longer occupy a slot.
create unique index one_occupied_appointment_per_slot
    on sahay_twin.appointments (slot_code) where status <> 'cancelled';
create index on sahay_twin.appointments (patient_code, status);
create index on sahay_twin.appointments (doctor_code, checked_in_at) where status = 'checked_in';

create table sahay_twin.reports (
    code text primary key,
    patient_code text not null references sahay_twin.patients(code),
    title text not null,
    status text not null check (status in ('ordered', 'processing', 'released', 'withdrawn')),
    revision integer not null check (revision >= 1),
    updated_at timestamptz not null,
    released_at timestamptz,
    check ((status = 'released') = (released_at is not null)),
    check (released_at <= updated_at)
);
create index on sahay_twin.reports (patient_code, updated_at desc);

create table sahay_twin.waitlist (
    code text primary key,
    patient_code text not null references sahay_twin.patients(code),
    department_code text not null references sahay_twin.departments(code),
    preferred_on date not null,
    status text not null check (status in ('waiting', 'offered', 'closed')),
    unique (patient_code, department_code, preferred_on)
);

-- An action and its receipt are committed with the appointment or waitlist change.
create table sahay_twin.actions (
    request_id uuid primary key,
    patient_code text not null references sahay_twin.patients(code),
    request jsonb not null,
    receipt jsonb,
    created_at timestamptz not null default now()
);

do $$
declare name text;
begin
    foreach name in array array[
        'hospital', 'departments', 'doctors', 'patients', 'slots', 'appointments', 'reports', 'waitlist', 'actions'
    ] loop
        execute format('alter table sahay_twin.%I enable row level security', name);
    end loop;
end
$$;

revoke all on all tables in schema sahay_twin from public, anon, authenticated, service_role;
comment on schema sahay_twin is 'Synthetic Sahay hospital twin. Access via the server-only RPC functions.';
