-- Run once after data/ferncastle_seed.sql in the Supabase SQL Editor.
-- Then create a dedicated LOGIN role in the Supabase Database Roles UI and
-- grant it membership in ferncastle_readonly. Store its connection URL only in
-- the SUPABASE_READONLY_DB_URL Colab Secret. Do not connect as postgres/owner.
-- The role is NOLOGIN here so its password is never stored in this repository.

create role ferncastle_readonly
    nologin nosuperuser nocreatedb nocreaterole noreplication nobypassrls;

grant usage on schema ferncastle to ferncastle_readonly;
grant select on
    ferncastle.customers,
    ferncastle.products,
    ferncastle.orders,
    ferncastle.order_items
to ferncastle_readonly;
revoke insert, update, delete, truncate, references, trigger on
    ferncastle.customers,
    ferncastle.products,
    ferncastle.orders,
    ferncastle.order_items
from ferncastle_readonly;

alter table ferncastle.customers enable row level security;
alter table ferncastle.products enable row level security;
alter table ferncastle.orders enable row level security;
alter table ferncastle.order_items enable row level security;

drop policy if exists ferncastle_reader_customer_scope on ferncastle.customers;
create policy ferncastle_reader_customer_scope on ferncastle.customers
    for select to ferncastle_readonly
    using (customer_id = nullif(current_setting('app.current_customer_id', true), ''));

drop policy if exists ferncastle_reader_order_scope on ferncastle.orders;
create policy ferncastle_reader_order_scope on ferncastle.orders
    for select to ferncastle_readonly
    using (customer_id = nullif(current_setting('app.current_customer_id', true), ''));

drop policy if exists ferncastle_reader_item_scope on ferncastle.order_items;
create policy ferncastle_reader_item_scope on ferncastle.order_items
    for select to ferncastle_readonly
    using (
        exists (
            select 1 from ferncastle.orders as o
            where o.order_id = order_items.order_id
        )
    );

drop policy if exists ferncastle_reader_product_scope on ferncastle.products;
create policy ferncastle_reader_product_scope on ferncastle.products
    for select to ferncastle_readonly
    using (
        exists (
            select 1
            from ferncastle.order_items as oi
            where oi.sku = products.sku
        )
    );

-- After creating a separate LOGIN role through Supabase Database Roles:
-- GRANT ferncastle_readonly TO <your_login_role>;
-- The runtime also starts each transaction with SET TRANSACTION READ ONLY and
-- sets app.current_customer_id from trusted application context.
