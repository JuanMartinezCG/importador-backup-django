--
-- PostgreSQL database dump
--
SET statement_timeout = 0;

COPY public.ventas_cliente (id, unique_id, nombre, email, activo) FROM stdin;
1	11111111-1111-1111-1111-111111111111	Empresa A	a@ejemplo.com	t
2	22222222-2222-2222-2222-222222222222	Empresa B	b@ejemplo.com	f
3	33333333-3333-3333-3333-333333333333	Empresa C (email repetido)	a@ejemplo.com	t
\.

COPY public.ventas_factura (id, unique_id, cliente_id, total, fecha, nota) FROM stdin;
10	aaaaaaaa-0000-0000-0000-000000000001	1	150000.50	2025-03-01 10:15:00-05	Primera\tcon tab
11	aaaaaaaa-0000-0000-0000-000000000002	2	99000.00	2025-03-02 08:00:00-05	\N
12	aaaaaaaa-0000-0000-0000-000000000003	99	500.00	2025-03-03 09:00:00-05	FK a cliente inexistente
\.

COPY public.tabla_que_no_existe (id, x) FROM stdin;
1	ignorar
\.
