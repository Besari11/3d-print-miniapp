create table if not exists public.print_admins (
    telegram_id bigint primary key,
    name text not null default '',
    status text not null default 'pending',
    created_at timestamptz not null default now()
);
alter table public.print_admins enable row level security;
revoke all on public.print_admins from anon, authenticated;
grant all on public.print_admins to service_role;
