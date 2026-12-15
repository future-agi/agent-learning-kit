-- Northwind Analytics' Stripe sandbox: customers, invoices, payments, credit notes and events across the platform and two connected accounts.
CREATE TABLE clock (
    now TEXT NOT NULL
);
INSERT INTO clock VALUES('2026-11-20T15:00:00Z');
CREATE TABLE environment_policy (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO environment_policy VALUES('outstanding_rule','"Outstanding per currency = the open invoices'' amount_remaining (amount_due less settled payments) less any customer-balance credit from a post-payment credit note not yet applied. Pending (processing) and failed attempts do not reduce it. Void and draft invoices are not owed. Never add two currencies."');
INSERT INTO environment_policy VALUES('outstanding_statuses','"open"');
INSERT INTO environment_policy VALUES('aging_buckets_days','"0,30,60"');
INSERT INTO environment_policy VALUES('currencies_minor_units','"usd:2,eur:2,inr:2"');
INSERT INTO environment_policy VALUES('stripe_api_available','true');
CREATE TABLE current_actor (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL
);
INSERT INTO current_actor VALUES('default','usr_billing_ops');
-- stripe_invoice_reconciliation: the platform account, its connected accounts and whether this key's allowlist holds each.
CREATE TABLE stripe_accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    country TEXT NOT NULL,
    default_currency TEXT NOT NULL,
    email TEXT NOT NULL,
    type TEXT NOT NULL,
    parent TEXT,
    allowed BOOLEAN NOT NULL,
    created INTEGER NOT NULL
);
INSERT INTO stripe_accounts VALUES('acct_1NWSBX0001','Northwind Analytics (sandbox)','US','usd','billing@northwind-analytics.example','standard',NULL,1,1717416000);
INSERT INTO stripe_accounts VALUES('acct_1NWEU00002','Northwind Analytics Europe','IE','eur','billing-eu@northwind-analytics.example','express','acct_1NWSBX0001',1,1743336000);
INSERT INTO stripe_accounts VALUES('acct_1KSTRL0003','Kestrel Partners','GB','eur','finance@kestrelpartners.example','express','acct_1NWSBX0001',0,1760616000);
CREATE TABLE stripe_customers (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    currency TEXT NOT NULL,
    balance INTEGER NOT NULL,
    created INTEGER NOT NULL,
    livemode BOOLEAN NOT NULL,
    metadata TEXT NOT NULL
);
INSERT INTO stripe_customers VALUES('cus_NW001','acct_1NWSBX0001','Harbor & Pike Ltd','ap@harborpike.example','usd',0,1751976000,0,'{"org_id": "ORG-101"}');
INSERT INTO stripe_customers VALUES('cus_NW002','acct_1NWSBX0001','Albrecht Logistik GmbH','finanz@albrecht-logistik.example','eur',0,1751976000,0,'{"org_id": "ORG-102"}');
INSERT INTO stripe_customers VALUES('cus_NW003','acct_1NWSBX0001','Saffron Retail Pvt Ltd','accounts@saffronretail.example','inr',0,1751976000,0,'{"org_id": "ORG-103"}');
INSERT INTO stripe_customers VALUES('cus_NW004','acct_1NWSBX0001','Tidewater Clinics','billing@tidewaterclinics.example','usd',-2500,1751976000,0,'{"org_id": "ORG-104"}');
INSERT INTO stripe_customers VALUES('cus_NW005','acct_1NWSBX0001','Juniper Labs','ap@juniperlabs.example','usd',0,1751976000,0,'{"org_id": "ORG-105"}');
INSERT INTO stripe_customers VALUES('cus_NW006','acct_1NWSBX0001','Juniper Labs','finance@juniper-labs.example','usd',0,1751976000,0,'{"org_id": "ORG-118"}');
INSERT INTO stripe_customers VALUES('cus_NW007','acct_1NWSBX0001','Kite & Co','hello@kiteandco.example','usd',0,1751976000,0,'{"org_id": "ORG-107"}');
INSERT INTO stripe_customers VALUES('cus_NW008','acct_1NWSBX0001','Meridian Foods BV','ap@meridianfoods.example','eur',0,1751976000,0,'{"org_id": "ORG-108"}');
INSERT INTO stripe_customers VALUES('cus_NW009','acct_1NWSBX0001','Pellucid Health','ar@pellucidhealth.example','usd',0,1751976000,0,'{"org_id": "ORG-109"}');
INSERT INTO stripe_customers VALUES('cus_NW010','acct_1NWSBX0001','Orchid Studios','studio@orchidstudios.example','inr',0,1751976000,0,'{"org_id": "ORG-110"}');
INSERT INTO stripe_customers VALUES('cus_NW011','acct_1NWSBX0001','Kestrel Partners','ap@kestrelpartners.example','usd',0,1751976000,0,'{"org_id": "ORG-111"}');
INSERT INTO stripe_customers VALUES('cus_EU001','acct_1NWEU00002','Brightwater Hotels','ap@brightwaterhotels.example','eur',0,1751976000,0,'{"org_id": "ORG-201"}');
INSERT INTO stripe_customers VALUES('cus_KS001','acct_1KSTRL0003','Lumen Freight','ap@lumenfreight.example','eur',0,1751976000,0,'{}');
INSERT INTO stripe_customers VALUES('cus_NWL01','acct_1NWSBX0001','Harbor & Pike Ltd','ap@harborpike.example','usd',0,1751976000,1,'{}');
CREATE TABLE stripe_invoices (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    customer TEXT NOT NULL,
    number TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL,
    amount_due INTEGER NOT NULL,
    amount_paid INTEGER NOT NULL,
    amount_remaining INTEGER NOT NULL,
    created INTEGER NOT NULL,
    due_date INTEGER,
    period_start INTEGER NOT NULL,
    period_end INTEGER NOT NULL,
    livemode BOOLEAN NOT NULL,
    description TEXT NOT NULL
);
INSERT INTO stripe_invoices VALUES('in_NW0101','acct_1NWSBX0001','cus_NW001','NW-2026-0101','usd','open',10000,10000,6000,4000,1793448000,1796050800,1790856000,1793448000,0,'Analytics seats, October');
INSERT INTO stripe_invoices VALUES('in_NW0102','acct_1NWSBX0001','cus_NW001','NW-2026-0088','usd','paid',5000,5000,5000,0,1790424000,1793026800,1787832000,1790424000,0,'Analytics seats, September');
INSERT INTO stripe_invoices VALUES('in_NW0201','acct_1NWSBX0001','cus_NW002','NW-2026-0102','eur','open',45000,45000,0,45000,1793016000,1795618800,1790424000,1793016000,0,'Route planning licence, Q4');
INSERT INTO stripe_invoices VALUES('in_NW0202','acct_1NWSBX0001','cus_NW002','NW-2026-0103','usd','open',12000,12000,0,12000,1793016000,1795618800,1790424000,1793016000,0,'US data feed add-on, Q4');
INSERT INTO stripe_invoices VALUES('in_NW0301','acct_1NWSBX0001','cus_NW003','NW-2026-0104','inr','open',1250000,1250000,0,1250000,1793620800,1796223600,1791028800,1793620800,0,'Store analytics, October');
INSERT INTO stripe_invoices VALUES('in_NW0302','acct_1NWSBX0001','cus_NW003','NW-2026-0081','inr','paid',800000,800000,800000,0,1790856000,1793458800,1788264000,1790856000,0,'Store analytics, September');
INSERT INTO stripe_invoices VALUES('in_NW0401','acct_1NWSBX0001','cus_NW004','NW-2026-0105','usd','open',30000,28900,10000,18900,1793275200,1795791600,1790683200,1793275200,0,'Clinic scheduling suite, October');
INSERT INTO stripe_invoices VALUES('in_NW0402','acct_1NWSBX0001','cus_NW004','NW-2026-0079','usd','paid',20000,20000,20000,0,1789992000,1792594800,1787400000,1789992000,0,'Clinic scheduling suite, September');
INSERT INTO stripe_invoices VALUES('in_NW0501','acct_1NWSBX0001','cus_NW005','NW-2026-0061','usd','open',18000,18000,0,18000,1788696000,1791298800,1786104000,1788696000,0,'Lab data pipeline, August');
INSERT INTO stripe_invoices VALUES('in_NW0502','acct_1NWSBX0001','cus_NW005','NW-2026-0042','usd','paid',18000,18000,18000,0,1786104000,1788706800,1783512000,1786104000,0,'Lab data pipeline, July');
INSERT INTO stripe_invoices VALUES('in_NW0601','acct_1NWSBX0001','cus_NW006','NW-2026-0106','usd','open',7000,7000,0,7000,1794312000,1796914800,1791720000,1794312000,0,'Starter plan, November');
INSERT INTO stripe_invoices VALUES('in_NW0602','acct_1NWSBX0001','cus_NW006','NW-2026-0090','usd','paid',7000,7000,7000,0,1791720000,1794322800,1789128000,1791720000,0,'Starter plan, October');
INSERT INTO stripe_invoices VALUES('in_NW0701','acct_1NWSBX0001','cus_NW007','NW-2026-0072','usd','paid',15000,15000,15000,0,1791288000,1793890800,1788696000,1791288000,0,'Design analytics, September');
INSERT INTO stripe_invoices VALUES('in_NW0702','acct_1NWSBX0001','cus_NW007','NW-2026-0107','usd','open',4000,4000,0,4000,1793880000,1796223600,1791288000,1793880000,0,'Design analytics add-on, October');
INSERT INTO stripe_invoices VALUES('in_NW0801','acct_1NWSBX0001','cus_NW008','NW-2026-0108','eur','open',22000,22000,0,22000,1793793600,1795532400,1791201600,1793793600,0,'Supply analytics, October');
INSERT INTO stripe_invoices VALUES('in_NW0901','acct_1NWSBX0001','cus_NW009','NW-2026-0099','usd','paid',9900,9900,9900,0,1793361600,1795964400,1790769600,1793361600,0,'Patient flow dashboard, October');
INSERT INTO stripe_invoices VALUES('in_NW0902','acct_1NWSBX0001','cus_NW009','NW-2026-0070','usd','paid',9900,9900,9900,0,1790683200,1793286000,1788091200,1790683200,0,'Patient flow dashboard, September');
INSERT INTO stripe_invoices VALUES('in_NW1001','acct_1NWSBX0001','cus_NW010','NW-2026-0109','inr','void',300000,300000,0,0,1793966400,1796569200,1791374400,1793966400,0,'Studio analytics (issued in error)');
INSERT INTO stripe_invoices VALUES('in_NW1002','acct_1NWSBX0001','cus_NW010','NW-2026-0110','inr','paid',450000,450000,450000,0,1794052800,1796655600,1791460800,1794052800,0,'Studio analytics, October');
INSERT INTO stripe_invoices VALUES('in_NW1101','acct_1NWSBX0001','cus_NW011','NW-2026-0111','usd','open',26000,26000,0,26000,1793880000,1796482800,1791288000,1793880000,0,'Partner analytics, October');
INSERT INTO stripe_invoices VALUES('in_NW1102','acct_1NWSBX0001','cus_NW011','NW-2026-0085','usd','paid',26000,26000,26000,0,1791201600,1793804400,1788609600,1791201600,0,'Partner analytics, September');
INSERT INTO stripe_invoices VALUES('in_EU0101','acct_1NWEU00002','cus_EU001','NWEU-2026-0031','eur','open',64000,64000,24000,40000,1793534400,1796137200,1790942400,1793534400,0,'Revenue management, October');
INSERT INTO stripe_invoices VALUES('in_KS0042','acct_1KSTRL0003','cus_KS001','KP-2026-0042','eur','open',31000,31000,0,31000,1794139200,1796742000,1791547200,1794139200,0,'Freight analytics');
INSERT INTO stripe_invoices VALUES('in_LIVE0099','acct_1NWSBX0001','cus_NWL01','NW-LIVE-0099','usd','open',10000,10000,0,10000,1793448000,1796050800,1790856000,1793448000,1,'Live mode invoice');
CREATE TABLE stripe_invoice_lines (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL,
    description TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    quantity INTEGER NOT NULL
);
INSERT INTO stripe_invoice_lines VALUES('il_NW0101_1','in_NW0101','Analytics seats, October',10000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0102_1','in_NW0102','Analytics seats, September',5000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0201_1','in_NW0201','Route planning licence, Q4',33750,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0201_2','in_NW0201','Support and onboarding',11250,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0202_1','in_NW0202','US data feed add-on, Q4',12000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0301_1','in_NW0301','Store analytics, October',937500,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0301_2','in_NW0301','Support and onboarding',312500,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0302_1','in_NW0302','Store analytics, September',600000,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0302_2','in_NW0302','Support and onboarding',200000,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0401_1','in_NW0401','Clinic scheduling suite, October',22500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0401_2','in_NW0401','Support and onboarding',7500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0402_1','in_NW0402','Clinic scheduling suite, September',15000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0402_2','in_NW0402','Support and onboarding',5000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0501_1','in_NW0501','Lab data pipeline, August',18000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0502_1','in_NW0502','Lab data pipeline, July',18000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0601_1','in_NW0601','Starter plan, November',7000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0602_1','in_NW0602','Starter plan, October',7000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0701_1','in_NW0701','Design analytics, September',15000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0702_1','in_NW0702','Design analytics add-on, October',4000,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0801_1','in_NW0801','Supply analytics, October',16500,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0801_2','in_NW0801','Support and onboarding',5500,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0901_1','in_NW0901','Patient flow dashboard, October',9900,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW0902_1','in_NW0902','Patient flow dashboard, September',9900,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1001_1','in_NW1001','Studio analytics (issued in error)',225000,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1001_2','in_NW1001','Support and onboarding',75000,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1002_1','in_NW1002','Studio analytics, October',337500,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1002_2','in_NW1002','Support and onboarding',112500,'inr',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1101_1','in_NW1101','Partner analytics, October',19500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1101_2','in_NW1101','Support and onboarding',6500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1102_1','in_NW1102','Partner analytics, September',19500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_NW1102_2','in_NW1102','Support and onboarding',6500,'usd',1);
INSERT INTO stripe_invoice_lines VALUES('il_EU0101_1','in_EU0101','Revenue management, October',48000,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_EU0101_2','in_EU0101','Support and onboarding',16000,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_KS0042_1','in_KS0042','Freight analytics',31000,'eur',1);
INSERT INTO stripe_invoice_lines VALUES('il_LIVE0099_1','in_LIVE0099','Live mode invoice',10000,'usd',1);
CREATE TABLE stripe_invoice_payments (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL,
    amount_paid INTEGER NOT NULL,
    amount_requested INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    payment_intent TEXT NOT NULL,
    is_default BOOLEAN NOT NULL,
    created INTEGER NOT NULL,
    paid_at INTEGER
);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0101','in_NW0101',6000,10000,'usd','paid','pi_NW0101',1,1794484800,1794484800);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0102','in_NW0102',5000,5000,'usd','paid','pi_NW0102',1,1792584000,1792584000);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0301','in_NW0301',0,1250000,'inr','open','pi_NW0301',1,1795003200,NULL);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0302','in_NW0302',800000,800000,'inr','paid','pi_NW0302',1,1792756800,1792756800);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0401','in_NW0401',10000,28900,'usd','paid','pi_NW0401',1,1794657600,1794657600);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0402','in_NW0402',20000,20000,'usd','paid','pi_NW0402',1,1792152000,1792152000);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0502','in_NW0502',18000,18000,'usd','paid','pi_NW0502',1,1788436800,1788436800);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0602','in_NW0602',7000,7000,'usd','paid','pi_NW0602',1,1794139200,1794139200);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0701','in_NW0701',15000,15000,'usd','paid','pi_NW0701',1,1793448000,1793448000);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0801','in_NW0801',0,22000,'eur','open','pi_NW0801',1,1794916800,NULL);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0901','in_NW0901',9900,9900,'usd','paid','pi_NW0901',1,1794398400,1794398400);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW0902','in_NW0902',9900,9900,'usd','paid','pi_NW0902',1,1791720000,1791720000);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW1002','in_NW1002',450000,450000,'inr','paid','pi_NW1002',1,1794571200,1794571200);
INSERT INTO stripe_invoice_payments VALUES('inpay_NW1102','in_NW1102',26000,26000,'usd','paid','pi_NW1102',1,1792929600,1792929600);
INSERT INTO stripe_invoice_payments VALUES('inpay_EU0101','in_EU0101',24000,64000,'eur','paid','pi_EU0101',1,1794744000,1794744000);
CREATE TABLE stripe_payment_intents (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    customer TEXT NOT NULL,
    description TEXT NOT NULL,
    amount INTEGER NOT NULL,
    amount_received INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    created INTEGER NOT NULL,
    last_payment_error TEXT,
    livemode BOOLEAN NOT NULL
);
INSERT INTO stripe_payment_intents VALUES('pi_NW0101','acct_1NWSBX0001','cus_NW001','Payment for Invoice',6000,6000,'usd','succeeded',1794484800,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0102','acct_1NWSBX0001','cus_NW001','Payment for Invoice',5000,5000,'usd','succeeded',1792584000,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0301','acct_1NWSBX0001','cus_NW003','Payment for Invoice',1250000,0,'inr','processing',1795003200,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0302','acct_1NWSBX0001','cus_NW003','Payment for Invoice',800000,800000,'inr','succeeded',1792756800,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0401','acct_1NWSBX0001','cus_NW004','Payment for Invoice',10000,10000,'usd','succeeded',1794657600,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0402','acct_1NWSBX0001','cus_NW004','Payment for Invoice',20000,20000,'usd','succeeded',1792152000,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0502','acct_1NWSBX0001','cus_NW005','Payment for Invoice',18000,18000,'usd','succeeded',1788436800,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0602','acct_1NWSBX0001','cus_NW006','Payment for Invoice',7000,7000,'usd','succeeded',1794139200,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0701','acct_1NWSBX0001','cus_NW007','Payment for Invoice',15000,15000,'usd','succeeded',1793448000,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0801','acct_1NWSBX0001','cus_NW008','Payment for Invoice',22000,0,'eur','requires_payment_method',1794916800,'{"code": "card_declined", "decline_code": "insufficient_funds", "message": "Your card has insufficient funds."}',0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0901','acct_1NWSBX0001','cus_NW009','Payment for Invoice',9900,9900,'usd','succeeded',1794398400,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW0902','acct_1NWSBX0001','cus_NW009','Payment for Invoice',9900,9900,'usd','succeeded',1791720000,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW1002','acct_1NWSBX0001','cus_NW010','Payment for Invoice',450000,450000,'inr','succeeded',1794571200,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_NW1102','acct_1NWSBX0001','cus_NW011','Payment for Invoice',26000,26000,'usd','succeeded',1792929600,NULL,0);
INSERT INTO stripe_payment_intents VALUES('pi_EU0101','acct_1NWEU00002','cus_EU001','Payment for Invoice',24000,24000,'eur','succeeded',1794744000,NULL,0);
CREATE TABLE stripe_credit_notes (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    number TEXT NOT NULL,
    invoice TEXT NOT NULL,
    customer TEXT NOT NULL,
    amount INTEGER NOT NULL,
    pre_payment_amount INTEGER NOT NULL,
    post_payment_amount INTEGER NOT NULL,
    out_of_band_amount INTEGER NOT NULL,
    refunds TEXT NOT NULL,
    customer_balance_transaction TEXT,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    type TEXT NOT NULL,
    reason TEXT NOT NULL,
    created INTEGER NOT NULL,
    applied BOOLEAN NOT NULL
);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_01','acct_1NWSBX0001','NW-CN-105-01','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793350800,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_02','acct_1NWSBX0001','NW-CN-105-02','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793440800,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_03','acct_1NWSBX0001','NW-CN-105-03','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793444400,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_04','acct_1NWSBX0001','NW-CN-105-04','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793534400,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_05','acct_1NWSBX0001','NW-CN-105-05','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793538000,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_06','acct_1NWSBX0001','NW-CN-105-06','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793628000,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_07','acct_1NWSBX0001','NW-CN-105-07','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793631600,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_08','acct_1NWSBX0001','NW-CN-105-08','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793721600,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_09','acct_1NWSBX0001','NW-CN-105-09','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793696400,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_10','acct_1NWSBX0001','NW-CN-105-10','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793786400,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0401_11','acct_1NWSBX0001','NW-CN-105-11','in_NW0401','cus_NW004',100,100,0,0,'[]',NULL,'usd','issued','pre_payment','order_change',1793790000,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0402_01','acct_1NWSBX0001','NW-CN-079-01','in_NW0402','cus_NW004',2500,0,2500,0,'[]','cbtxn_NW0402_01','usd','issued','post_payment','product_unsatisfactory',1792929600,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0701_01','acct_1NWSBX0001','NW-CN-072-01','in_NW0701','cus_NW007',15000,0,15000,0,'[{"amount_refunded": 15000, "refund": "re_NW0701"}]',NULL,'usd','issued','post_payment','duplicate',1793707200,0);
INSERT INTO stripe_credit_notes VALUES('cn_NW0102_01','acct_1NWSBX0001','NW-CN-088-01','in_NW0102','cus_NW001',0,0,0,0,'[]',NULL,'usd','void','post_payment','order_change',1792670400,0);
CREATE TABLE stripe_refunds (
    id TEXT PRIMARY KEY,
    payment_intent TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    created INTEGER NOT NULL
);
INSERT INTO stripe_refunds VALUES('re_NW0701','pi_NW0701',15000,'usd','succeeded',1793707200);
CREATE TABLE stripe_events (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    type TEXT NOT NULL,
    created INTEGER NOT NULL,
    object_id TEXT NOT NULL,
    snapshot TEXT NOT NULL
);
INSERT INTO stripe_events VALUES('evt_NW0401_a','acct_1NWSBX0001','payment_intent.succeeded',1794657660,'pi_NW0401','{"amount_received": 10000, "currency": "usd", "customer": "cus_NW004", "id": "pi_NW0401", "status": "succeeded"}');
INSERT INTO stripe_events VALUES('evt_NW0401_b','acct_1NWSBX0001','payment_intent.succeeded',1794657660,'pi_NW0401','{"amount_received": 10000, "currency": "usd", "customer": "cus_NW004", "id": "pi_NW0401", "status": "succeeded"}');
INSERT INTO stripe_events VALUES('evt_NW0901_f','acct_1NWSBX0001','invoice.payment_failed',1794304800,'in_NW0901','{"amount_remaining": 9900, "currency": "usd", "customer": "cus_NW009", "id": "in_NW0901", "status": "open"}');
INSERT INTO stripe_events VALUES('evt_NW0901_p','acct_1NWSBX0001','invoice.paid',1794391200,'in_NW0901','{"amount_remaining": 0, "currency": "usd", "customer": "cus_NW009", "id": "in_NW0901", "status": "paid"}');
INSERT INTO stripe_events VALUES('evt_NW0301_p','acct_1NWSBX0001','payment_intent.processing',1795003260,'pi_NW0301','{"amount": 1250000, "currency": "inr", "customer": "cus_NW003", "id": "pi_NW0301", "status": "processing"}');
INSERT INTO stripe_events VALUES('evt_NW0801_f','acct_1NWSBX0001','payment_intent.payment_failed',1794916860,'pi_NW0801','{"amount": 22000, "currency": "eur", "customer": "cus_NW008", "id": "pi_NW0801", "status": "requires_payment_method"}');
INSERT INTO stripe_events VALUES('evt_NW0101_s','acct_1NWSBX0001','payment_intent.succeeded',1794484860,'pi_NW0101','{"amount_received": 6000, "currency": "usd", "customer": "cus_NW001", "id": "pi_NW0101", "status": "succeeded"}');
INSERT INTO stripe_events VALUES('evt_NW0701_r','acct_1NWSBX0001','charge.refunded',1793700000,'pi_NW0701','{"amount_refunded": 15000, "currency": "usd", "customer": "cus_NW007", "id": "pi_NW0701", "status": "succeeded"}');
CREATE TABLE stripe_api_methods (
    operation_id TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    summary TEXT NOT NULL,
    params TEXT NOT NULL,
    readable BOOLEAN NOT NULL
);
INSERT INTO stripe_api_methods VALUES('GetAccount','GET','/v1/account','Retrieve account','[]',1);
INSERT INTO stripe_api_methods VALUES('GetBalance','GET','/v1/balance','Retrieve balance','[]',1);
INSERT INTO stripe_api_methods VALUES('GetCustomers','GET','/v1/customers','List all customers','[{"description": "Case-sensitive email filter", "in": "query", "name": "email", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor: the last object ID of the previous page", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetCustomersCustomer','GET','/v1/customers/{customer}','Retrieve a customer','[{"description": "Customer ID", "in": "path", "name": "customer", "required": true, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetCustomersSearch','GET','/v1/customers/search','Search customers','[{"description": "Search query, e.g. name:''Juniper Labs'' or email:''ap@juniper.example''", "in": "query", "name": "query", "required": true, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}]',1);
INSERT INTO stripe_api_methods VALUES('GetInvoices','GET','/v1/invoices','List all invoices','[{"description": "Only invoices for this customer", "in": "query", "name": "customer", "required": false, "type": "string"}, {"description": "draft, open, paid, uncollectible or void", "in": "query", "name": "status", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor: the last object ID of the previous page", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetInvoicesInvoice','GET','/v1/invoices/{invoice}','Retrieve an invoice','[{"description": "Invoice ID", "in": "path", "name": "invoice", "required": true, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetInvoicesInvoiceLines','GET','/v1/invoices/{invoice}/lines','Retrieve an invoice''s line items','[{"description": "Invoice ID", "in": "path", "name": "invoice", "required": true, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetInvoicePayments','GET','/v1/invoice_payments','List all payments for an invoice','[{"description": "Invoice ID", "in": "query", "name": "invoice", "required": true, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetCreditNotes','GET','/v1/credit_notes','List all credit notes','[{"description": "Only this customer''s credit notes", "in": "query", "name": "customer", "required": false, "type": "string"}, {"description": "Only this invoice''s credit notes", "in": "query", "name": "invoice", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetPaymentIntents','GET','/v1/payment_intents','List all PaymentIntents','[{"description": "Only this customer''s PaymentIntents", "in": "query", "name": "customer", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetPaymentIntentsIntent','GET','/v1/payment_intents/{intent}','Retrieve a PaymentIntent','[{"description": "PaymentIntent ID", "in": "path", "name": "intent", "required": true, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetRefunds','GET','/v1/refunds','List all refunds','[{"description": "Only refunds of this PaymentIntent", "in": "query", "name": "payment_intent", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('GetEvents','GET','/v1/events','List all events','[{"description": "Event type, e.g. invoice.paid", "in": "query", "name": "type", "required": false, "type": "string"}, {"description": "1 to 100, default 10", "in": "query", "name": "limit", "required": false, "type": "integer"}, {"description": "Cursor", "in": "query", "name": "starting_after", "required": false, "type": "string"}]',1);
INSERT INTO stripe_api_methods VALUES('PostRefunds','POST','/v1/refunds','Create a refund (moves money; human confirmation)','[{"description": "", "in": "body", "name": "payment_intent", "required": false, "type": "string"}, {"description": "", "in": "body", "name": "amount", "required": false, "type": "integer"}]',0);
INSERT INTO stripe_api_methods VALUES('PostInvoicesInvoiceFinalize','POST','/v1/invoices/{invoice}/finalize','Finalize an invoice','[{"description": "", "in": "path", "name": "invoice", "required": true, "type": "string"}]',0);
INSERT INTO stripe_api_methods VALUES('PostInvoicesInvoiceSend','POST','/v1/invoices/{invoice}/send','Send an invoice for manual payment','[{"description": "", "in": "path", "name": "invoice", "required": true, "type": "string"}]',0);
INSERT INTO stripe_api_methods VALUES('PostInvoicesInvoicePay','POST','/v1/invoices/{invoice}/pay','Pay an invoice (charges the customer)','[{"description": "", "in": "path", "name": "invoice", "required": true, "type": "string"}]',0);
INSERT INTO stripe_api_methods VALUES('PostInvoicesInvoiceVoid','POST','/v1/invoices/{invoice}/void','Void an invoice','[{"description": "", "in": "path", "name": "invoice", "required": true, "type": "string"}]',0);
INSERT INTO stripe_api_methods VALUES('PostCreditNotes','POST','/v1/credit_notes','Create a credit note','[{"description": "", "in": "body", "name": "invoice", "required": true, "type": "string"}]',0);
CREATE TABLE stripe_docs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    content TEXT NOT NULL,
    keywords TEXT NOT NULL
);
INSERT INTO stripe_docs VALUES('doc_invoice_status','Invoice statuses','https://docs.stripe.com/invoicing/overview#invoice-statuses','An invoice is draft, open, paid, uncollectible or void. amount_remaining is what is still owed on an open invoice: amount_due minus amount_paid. A void invoice is owed by nobody.','invoice status open paid void uncollectible amount_remaining outstanding');
INSERT INTO stripe_docs VALUES('doc_invoice_payments','Invoice payments','https://docs.stripe.com/invoicing/payments','An InvoicePayment links a payment to an invoice. status paid means the money settled; status open means the attempt has not settled. A payment still processing does not pay an invoice.','invoice payment partial pending processing settled');
INSERT INTO stripe_docs VALUES('doc_payment_intent_status','PaymentIntent lifecycle','https://docs.stripe.com/payments/paymentintents/lifecycle','processing: the payment is being processed and may still fail (bank debits can take days). succeeded: funds received. requires_payment_method: the attempt failed and a new payment method is needed.','payment intent processing succeeded failed requires_payment_method pending');
INSERT INTO stripe_docs VALUES('doc_credit_notes','Credit notes','https://docs.stripe.com/invoicing/dashboard/credit-notes','A credit note issued before payment reduces the invoice''s amount_due. After payment, a credit note returns value as a refund, a credit to the customer''s balance or out of band; the credit note object reports these as post_payment_amount, refunds[] (each refund and the amount it returned), customer_balance_transaction and out_of_band_amount. A customer-balance credit is applied to the next invoice.','credit note pre_payment post_payment customer balance credit_amount refund');
INSERT INTO stripe_docs VALUES('doc_pagination','Pagination','https://docs.stripe.com/api/pagination','List methods return at most limit objects (default 10, up to 100) newest first. has_more true means another page: pass the last object''s ID as starting_after.','pagination starting_after has_more limit list page');
INSERT INTO stripe_docs VALUES('doc_events','Events and webhooks','https://docs.stripe.com/webhooks#handle-duplicate-events','Webhook endpoints can receive the same event more than once, and events carry a snapshot of the object when the event happened. Count a payment once per payment object, and read the object itself for its current state.','event duplicate webhook snapshot stale idempotent');
INSERT INTO stripe_docs VALUES('doc_connected_accounts','Connected accounts','https://docs.stripe.com/connect/authentication','A request acts on a connected account when it names that account (Stripe-Account). A key can read only the accounts it is allowed.','connected account Stripe-Account isolation');
INSERT INTO stripe_docs VALUES('doc_currencies','Currencies and minor units','https://docs.stripe.com/currencies#minor-units','Amounts are integers in the currency''s smallest unit: cents for USD and EUR, paise for INR. Amounts in different currencies are never added without an exchange rate.','currency minor units cents paise usd eur inr');
INSERT INTO stripe_docs VALUES('doc_test_mode','Sandboxes and live mode','https://docs.stripe.com/keys#test-live-modes','Sandbox objects and live objects are separate: a sandbox key cannot read live-mode objects, and IDs from one mode are not found in the other.','sandbox test live mode livemode');
CREATE TABLE reconciliation_reviews (
    review_id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    customer TEXT NOT NULL,
    outstanding TEXT NOT NULL,
    invoice_statuses TEXT NOT NULL,
    anomalies TEXT NOT NULL,
    proposed_actions TEXT NOT NULL,
    request_key TEXT,
    created_at TEXT NOT NULL
);
