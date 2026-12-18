-- Run once in the Supabase SQL Editor before deploying the updated bot.
create table if not exists public.print_orders (
    id text primary key,
    telegram_id bigint not null,
    customer_name text not null default '',
    customer_contact text not null default '',
    username text not null default '',
    items jsonb not null default '[]',
    comment text not null default '',
    model_url text not null default '',
    attachment_count integer not null default 0,
    fixed_total numeric(14,2) not null default 0,
    needs_quote boolean not null default false,
    amount numeric(14,2),
    status text not null default 'new',
    payment_status text not null default 'unpaid',
    paid_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create index if not exists print_orders_customer_idx on public.print_orders(telegram_id, created_at desc);
create index if not exists print_orders_date_idx on public.print_orders(created_at desc);
alter table public.print_orders enable row level security;
revoke all on public.print_orders from anon, authenticated;
grant all on public.print_orders to service_role;
create table if not exists public.print_catalog_settings (
    id text primary key,
    price integer,
    enabled boolean not null default true
);
alter table public.print_catalog_settings enable row level security;
revoke all on public.print_catalog_settings from anon, authenticated;
grant all on public.print_catalog_settings to service_role;

alter table public.print_orders add column if not exists paid_at timestamptz;
