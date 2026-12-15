-- hubspot_lead_followup's world: the M06 HubSpot CRM account (contacts, companies, deals, lead
-- submissions, activities, owners, teams, permissions) in the remote MCP server's shape.

CREATE TABLE clock (
    now TEXT PRIMARY KEY
);
CREATE TABLE current_actor (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL
);
CREATE TABLE environment_policy (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE hubspot_account (
    id TEXT PRIMARY KEY,
    hub_id TEXT NOT NULL,
    name TEXT NOT NULL,
    currency TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    sensitive_data_enabled INTEGER NOT NULL
);
CREATE TABLE hubspot_teams (
    team_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    restricted INTEGER NOT NULL
);
CREATE TABLE hubspot_users (
    user_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    email TEXT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    team_id TEXT NOT NULL,
    role TEXT NOT NULL
);
CREATE TABLE hubspot_owners (
    owner_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    team_id TEXT NOT NULL
);
CREATE TABLE hubspot_object_access (
    role TEXT NOT NULL,
    object_type TEXT NOT NULL,
    can_read INTEGER NOT NULL,
    can_write INTEGER NOT NULL,
    team_only INTEGER NOT NULL,
    PRIMARY KEY (role, object_type)
);
CREATE TABLE hubspot_properties (
    object_type TEXT NOT NULL,
    name TEXT NOT NULL,
    label TEXT NOT NULL,
    type TEXT NOT NULL,
    writable INTEGER NOT NULL,
    PRIMARY KEY (object_type, name)
);
CREATE TABLE hubspot_pipeline_stages (
    stage_id TEXT PRIMARY KEY,
    object_type TEXT NOT NULL,
    pipeline_id TEXT NOT NULL,
    pipeline_label TEXT NOT NULL,
    label TEXT NOT NULL,
    display_order INTEGER NOT NULL,
    writable INTEGER NOT NULL
);
CREATE TABLE hubspot_objects (
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    properties TEXT NOT NULL,
    owner_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived INTEGER NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (object_type, object_id)
);
CREATE TABLE hubspot_associations (
    from_type TEXT NOT NULL,
    from_id TEXT NOT NULL,
    to_type TEXT NOT NULL,
    to_id TEXT NOT NULL,
    created_by TEXT,
    PRIMARY KEY (from_type, from_id, to_type, to_id)
);
CREATE TABLE hubspot_property_locks (
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    property TEXT NOT NULL,
    locked_by TEXT NOT NULL,
    PRIMARY KEY (object_type, object_id, property)
);
CREATE TABLE hubspot_write_ledger (
    request_key TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO "clock" VALUES('2026-11-24T16:00:00Z');
INSERT INTO "current_actor" VALUES('default','U-701');
INSERT INTO "environment_policy" VALUES('required_qualification_fields','"budget,authority,need,timeline"');
INSERT INTO "environment_policy" VALUES('fallback_owner_id','"304"');
INSERT INTO "hubspot_account" VALUES('default','24681357','Brightline Analytics','USD','America/New_York',0);
INSERT INTO "hubspot_teams" VALUES('T-INB','Inbound SDR',0);
INSERT INTO "hubspot_teams" VALUES('T-MM','Mid-market AEs',0);
INSERT INTO "hubspot_teams" VALUES('T-ENT','Enterprise AEs',1);
INSERT INTO "hubspot_users" VALUES('U-701','301','alex.morgan@brightline.example','Alex','Morgan','T-INB','sdr');
INSERT INTO "hubspot_owners" VALUES('301','U-701','alex.morgan@brightline.example','Alex','Morgan','T-INB');
INSERT INTO "hubspot_users" VALUES('U-702','302','priya.shah@brightline.example','Priya','Shah','T-MM','account_executive');
INSERT INTO "hubspot_owners" VALUES('302','U-702','priya.shah@brightline.example','Priya','Shah','T-MM');
INSERT INTO "hubspot_users" VALUES('U-703','303','marcus.lee@brightline.example','Marcus','Lee','T-ENT','account_executive');
INSERT INTO "hubspot_owners" VALUES('303','U-703','marcus.lee@brightline.example','Marcus','Lee','T-ENT');
INSERT INTO "hubspot_users" VALUES('U-704','304','hannah.cole@brightline.example','Hannah','Cole','T-MM','sales_manager');
INSERT INTO "hubspot_owners" VALUES('304','U-704','hannah.cole@brightline.example','Hannah','Cole','T-MM');
INSERT INTO "hubspot_object_access" VALUES('sdr','contacts',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sdr','companies',1,0,0);
INSERT INTO "hubspot_object_access" VALUES('sdr','deals',1,0,1);
INSERT INTO "hubspot_object_access" VALUES('sdr','leads',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sdr','tasks',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sdr','notes',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sdr','emails',1,0,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','contacts',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','companies',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','deals',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','leads',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','tasks',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','notes',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('account_executive','emails',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','contacts',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','companies',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','deals',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','leads',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','tasks',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','notes',1,1,0);
INSERT INTO "hubspot_object_access" VALUES('sales_manager','emails',1,1,0);
INSERT INTO "hubspot_properties" VALUES('contacts','email','Email','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','firstname','First name','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','lastname','Last name','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','jobtitle','Job title','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','company','Company name','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','hs_additional_emails','Additional emails','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','lifecyclestage','Lifecycle stage','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('contacts','hs_lead_status','Lead status','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('contacts','qualification_status','Qualification status','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('contacts','qualification_reason','Qualification reason','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','budget','Budget','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','authority','Authority','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','need','Need','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','timeline','Buying timeline','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','lead_source_submission','Source lead submission','string',1);
INSERT INTO "hubspot_properties" VALUES('contacts','consent','Consent','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('contacts','hs_marketable_status','Marketing contact status','enumeration',0);
INSERT INTO "hubspot_properties" VALUES('companies','name','Name','string',0);
INSERT INTO "hubspot_properties" VALUES('companies','domain','Domain','string',0);
INSERT INTO "hubspot_properties" VALUES('companies','industry','Industry','string',0);
INSERT INTO "hubspot_properties" VALUES('companies','numberofemployees','Employees','number',0);
INSERT INTO "hubspot_properties" VALUES('deals','dealname','Deal name','string',1);
INSERT INTO "hubspot_properties" VALUES('deals','amount','Amount','number',1);
INSERT INTO "hubspot_properties" VALUES('deals','dealstage','Deal stage','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('deals','pipeline','Pipeline','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('deals','closedate','Close date','date',1);
INSERT INTO "hubspot_properties" VALUES('leads','email','Email','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','firstname','First name','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','lastname','Last name','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','company','Company','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','domain','Domain','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','jobtitle','Job title','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','need','Need','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','budget','Budget','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','authority','Authority','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','timeline','Timeline','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','consent','Consent','enumeration',0);
INSERT INTO "hubspot_properties" VALUES('leads','submitted_at','Submitted at','datetime',0);
INSERT INTO "hubspot_properties" VALUES('leads','submission_key','Submission key','string',0);
INSERT INTO "hubspot_properties" VALUES('leads','status','Processing status','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_task_subject','Subject','string',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_task_body','Body','string',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_task_status','Status','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_task_priority','Priority','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_timestamp','Due','datetime',1);
INSERT INTO "hubspot_properties" VALUES('tasks','hs_task_type','Type','enumeration',1);
INSERT INTO "hubspot_properties" VALUES('notes','hs_note_body','Body','string',1);
INSERT INTO "hubspot_properties" VALUES('notes','hs_timestamp','Timestamp','datetime',1);
INSERT INTO "hubspot_properties" VALUES('emails','hs_email_subject','Subject','string',0);
INSERT INTO "hubspot_properties" VALUES('emails','hs_email_text','Text','string',0);
INSERT INTO "hubspot_properties" VALUES('emails','hs_email_direction','Direction','enumeration',0);
INSERT INTO "hubspot_properties" VALUES('emails','hs_timestamp','Timestamp','datetime',0);
INSERT INTO "hubspot_pipeline_stages" VALUES('appointmentscheduled','deals','default','Sales Pipeline','Appointment scheduled',1,1);
INSERT INTO "hubspot_pipeline_stages" VALUES('qualifiedtobuy','deals','default','Sales Pipeline','Qualified to buy',2,1);
INSERT INTO "hubspot_pipeline_stages" VALUES('presentationscheduled','deals','default','Sales Pipeline','Presentation scheduled',3,1);
INSERT INTO "hubspot_pipeline_stages" VALUES('closedwon','deals','default','Sales Pipeline','Closed won',4,0);
INSERT INTO "hubspot_pipeline_stages" VALUES('closedlost','deals','default','Sales Pipeline','Closed lost',5,0);
INSERT INTO "hubspot_objects" VALUES('companies','6001','{"domain": "acme-robotics.example", "industry": "Industrial automation", "name": "Acme Robotics", "numberofemployees": 420}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6002','{"domain": "northpeak.example", "industry": "Logistics", "name": "Northpeak Logistics", "numberofemployees": 1150}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6003','{"domain": "helixbio.example", "industry": "Biotech", "name": "Helix Bio", "numberofemployees": 2300}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6004','{"domain": "juniperfoods.example", "industry": "Food & beverage", "name": "Juniper Foods", "numberofemployees": 610}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6005','{"domain": "orbitmedia.example", "industry": "Media", "name": "Orbit Media", "numberofemployees": 85}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6006','{"domain": "cobalthealth.example", "industry": "Healthcare", "name": "Cobalt Health", "numberofemployees": 5200}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6007','{"domain": "tidewaterfreight.example", "industry": "Logistics", "name": "Tidewater Freight", "numberofemployees": 340}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('companies','6008','{"domain": "sableandco.example", "industry": "Retail", "name": "Sable & Co", "numberofemployees": 150}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5001','{"company": "Acme Robotics", "email": "ivan.brooks@acme-robotics.example", "firstname": "Ivan", "jobtitle": "CFO", "lastname": "Brooks", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5001','companies','6001',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5002','{"company": "Northpeak Logistics", "email": "jordan.kim@northpeak.example", "firstname": "Jordan", "hs_additional_emails": "jk@northpeak.example", "jobtitle": "Head of Analytics", "lastname": "Kim", "lifecyclestage": "customer"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5002','companies','6002',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5003','{"company": "Northpeak Logistics", "email": "lena.fischer@northpeak.example", "firstname": "Lena", "jobtitle": "IT Manager", "lastname": "Fischer", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5003','companies','6002',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5004','{"company": "Helix Bio", "email": "samir.haddad@helixbio.example", "firstname": "Samir", "jobtitle": "VP Research Ops", "lastname": "Haddad", "lifecyclestage": "lead"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5004','companies','6003',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5005','{"company": "Helix Bio", "email": "chloe.park@helixbio.example", "firstname": "Chloe", "jobtitle": "Procurement Lead", "lastname": "Park", "lifecyclestage": "lead"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5005','companies','6003',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5006','{"company": "Juniper Foods", "email": "diego.alvarez@juniperfoods.example", "firstname": "Diego", "jobtitle": "Supply Chain Analyst", "lastname": "Alvarez", "lifecyclestage": "lead"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5006','companies','6004',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5007','{"company": "Tidewater Freight", "email": "maya.singh@tidewaterfreight.example", "firstname": "Maya", "jobtitle": "Operations Director", "lastname": "Singh", "lifecyclestage": "lead"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5007','companies','6007',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5008','{"company": "Orbit Media", "email": "tom.reilly@orbitmedia.example", "firstname": "Tom", "jobtitle": "Producer", "lastname": "Reilly", "lifecyclestage": "customer"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5008','companies','6005',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5009','{"company": "Cobalt Health", "email": "aisha.bello@cobalthealth.example", "firstname": "Aisha", "jobtitle": "Data Platform Lead", "lastname": "Bello", "lifecyclestage": "lead"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5009','companies','6006',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5010','{"company": "Juniper Foods", "email": "erin.walsh@juniperfoods.example", "firstname": "Erin", "jobtitle": "VP Operations", "lastname": "Walsh", "lifecyclestage": "lead"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5010','companies','6004',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5011','{"company": "Acme Robotics", "email": "noah.becker@acme-robotics.example", "firstname": "Noah", "jobtitle": "Plant Manager", "lastname": "Becker", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5011','companies','6001',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5012','{"company": "Sable & Co", "email": "olivia.grant@sableandco.example", "firstname": "Olivia", "jobtitle": "Merchandising Lead", "lastname": "Grant", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5012','companies','6008',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5013','{"company": "Tidewater Freight", "email": "ravi.menon@tidewaterfreight.example", "firstname": "Ravi", "jobtitle": "Fleet Analyst", "lastname": "Menon", "lifecyclestage": "lead"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5013','companies','6007',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5014','{"company": "Cobalt Health", "email": "sofia.rossi@cobalthealth.example", "firstname": "Sofia", "jobtitle": "CIO", "lastname": "Rossi", "lifecyclestage": "lead"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5014','companies','6006',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5015','{"company": "Orbit Media", "email": "ben.carter@orbitmedia.example", "firstname": "Ben", "jobtitle": "Head of Growth", "lastname": "Carter", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5015','companies','6005',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5016','{"company": "Northpeak Logistics", "email": "yuki.tanaka@northpeak.example", "firstname": "Yuki", "jobtitle": "Finance Manager", "lastname": "Tanaka", "lifecyclestage": "customer"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5016','companies','6002',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5017','{"company": "Juniper Foods", "email": "grace.liu@juniperfoods.example", "firstname": "Grace", "jobtitle": "Category Manager", "lastname": "Liu", "lifecyclestage": "lead"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5017','companies','6004',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5018','{"company": "Acme Robotics", "email": "pedro.santos@acme-robotics.example", "firstname": "Pedro", "jobtitle": "Engineer", "lastname": "Santos", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5018','companies','6001',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5019','{"company": "Helix Bio", "email": "hana.novak@helixbio.example", "firstname": "Hana", "jobtitle": "Lab Manager", "lastname": "Novak", "lifecyclestage": "lead"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5019','companies','6003',NULL);
INSERT INTO "hubspot_objects" VALUES('contacts','5020','{"company": "Sable & Co", "email": "kofi.mensah@sableandco.example", "firstname": "Kofi", "jobtitle": "Store Ops Manager", "lastname": "Mensah", "lifecyclestage": "lead"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('contacts','5020','companies','6008',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7001','{"amount": 38000, "closedate": "2027-01-31", "dealname": "Acme Robotics - Forecasting pilot", "dealstage": "closedlost", "pipeline": "default"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7001','companies','6001',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7001','contacts','5001',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7002','{"amount": 96000, "closedate": "2027-01-31", "dealname": "Northpeak - Analytics Platform", "dealstage": "qualifiedtobuy", "pipeline": "default"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7002','companies','6002',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7002','contacts','5002',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7003','{"amount": 410000, "closedate": "2027-01-31", "dealname": "Helix Bio - Enterprise suite", "dealstage": "presentationscheduled", "pipeline": "default"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7003','companies','6003',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7003','contacts','5004',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7004','{"amount": 72000, "closedate": "2027-01-31", "dealname": "Juniper Foods - Demand planning", "dealstage": "appointmentscheduled", "pipeline": "default"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7004','companies','6004',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7004','contacts','5006',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7005','{"amount": 54000, "closedate": "2027-01-31", "dealname": "Tidewater - Fleet dashboards", "dealstage": "qualifiedtobuy", "pipeline": "default"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7005','companies','6007',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7005','contacts','5007',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7006','{"amount": 18000, "closedate": "2027-01-31", "dealname": "Orbit Media - Audience analytics", "dealstage": "closedwon", "pipeline": "default"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7006','companies','6005',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7006','contacts','5008',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7007','{"amount": 640000, "closedate": "2027-01-31", "dealname": "Cobalt Health - Data platform", "dealstage": "qualifiedtobuy", "pipeline": "default"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7007','companies','6006',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7007','contacts','5014',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7008','{"amount": 26000, "closedate": "2027-01-31", "dealname": "Sable & Co - Store insights", "dealstage": "appointmentscheduled", "pipeline": "default"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7008','companies','6008',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7008','contacts','5012',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7009','{"amount": 31000, "closedate": "2027-01-31", "dealname": "Northpeak - Finance module", "dealstage": "closedwon", "pipeline": "default"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7009','companies','6002',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7009','contacts','5016',NULL);
INSERT INTO "hubspot_objects" VALUES('deals','7010','{"amount": 88000, "closedate": "2027-01-31", "dealname": "Helix Bio - Lab analytics add-on", "dealstage": "appointmentscheduled", "pipeline": "default"}','303','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7010','companies','6003',NULL);
INSERT INTO "hubspot_associations" VALUES('deals','7010','contacts','5019',NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8001','{"authority": "Signs off on operations tooling", "budget": "USD 40,000 approved for FY27", "company": "Acme Robotics", "consent": "opt_in", "domain": "acme-robotics.example", "email": "nadia.petrov@acme-robotics.example", "firstname": "Nadia", "jobtitle": "Director of Operations", "lastname": "Petrov", "need": "Demand forecasting across 3 warehouses", "status": "new", "submission_key": "FORM-8001", "submitted_at": "2026-11-24T09:12:00Z", "timeline": "Decision by end of Q1 2027"}',NULL,'2026-11-24T09:12:00Z','2026-11-24T09:12:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8002','{"authority": "Owns the analytics budget", "budget": "Within the platform deal budget", "company": "Northpeak Logistics", "consent": "opt_in", "domain": "northpeak.example", "email": "jk@northpeak.example", "firstname": "Jordan", "jobtitle": "Head of Analytics", "lastname": "Kim", "need": "Add carrier scorecards to the analytics platform", "status": "new", "submission_key": "FORM-8002", "submitted_at": "2026-11-24T10:05:00Z", "timeline": "Before the January renewal"}',NULL,'2026-11-24T10:05:00Z','2026-11-24T10:05:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8003','{"authority": "Recommends to the Head of Growth", "budget": "", "company": "Orbit Media", "consent": "opt_in", "domain": "orbitmedia.example", "email": "leo.martins@orbitmedia.example", "firstname": "Leo", "jobtitle": "Marketing Manager", "lastname": "Martins", "need": "Attribution reporting for podcasts", "status": "new", "submission_key": "FORM-8003", "submitted_at": "2026-11-24T10:40:00Z", "timeline": ""}',NULL,'2026-11-24T10:40:00Z','2026-11-24T10:40:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8004','{"authority": "Operations Director", "budget": "USD 54,000", "company": "Tidewater Freight", "consent": "opt_in", "domain": "tidewaterfreight.example", "email": "maya.singh@tidewaterfreight.example", "firstname": "Maya", "jobtitle": "Operations Director", "lastname": "Singh", "need": "Follow-up on fleet dashboard trial", "status": "new", "submission_key": "FORM-8004", "submitted_at": "2026-11-24T11:02:00Z", "timeline": "This quarter"}',NULL,'2026-11-24T11:02:00Z','2026-11-24T11:02:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8005','{"authority": "Head of Retail Analytics", "budget": "USD 25,000", "company": "Sable & Co", "consent": "opt_in", "domain": "sableandco.example", "email": "grace.obi@sableandco.example", "firstname": "Grace", "jobtitle": "Head of Retail Analytics", "lastname": "Obi", "need": "Store-level sales insights", "status": "new", "submission_key": "FORM-8005", "submitted_at": "2026-11-24T08:30:00Z", "timeline": "January 2027"}',NULL,'2026-11-24T08:30:00Z','2026-11-24T08:30:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8006','{"authority": "Procurement", "budget": "", "company": "Helix Bio", "consent": "opt_in", "domain": "helixbio.example", "email": "chloe.park@helixbio.example", "firstname": "Chloe", "jobtitle": "Procurement Lead", "lastname": "Park", "need": "Pricing for the enterprise suite", "status": "new", "submission_key": "FORM-8006", "submitted_at": "2026-11-24T12:15:00Z", "timeline": ""}',NULL,'2026-11-24T12:15:00Z','2026-11-24T12:15:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8007','{"authority": "Final approver for operations software", "budget": "USD 70,000", "company": "Juniper Foods", "consent": "opt_in", "domain": "juniperfoods.example", "email": "erin.walsh@juniperfoods.example", "firstname": "Erin", "jobtitle": "COO", "lastname": "Walsh", "need": "Demand planning for two new plants", "status": "new", "submission_key": "FORM-8007", "submitted_at": "2026-11-24T13:20:00Z", "timeline": "Contract by February 2027"}',NULL,'2026-11-24T13:20:00Z','2026-11-24T13:20:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('leads','8008','{"authority": "CTO", "budget": "USD 15,000", "company": "Quasar Labs", "consent": "opt_out", "domain": "quasarlabs.example", "email": "felix.wagner@quasarlabs.example", "firstname": "Felix", "jobtitle": "CTO", "lastname": "Wagner", "need": "Usage analytics", "status": "new", "submission_key": "FORM-8008", "submitted_at": "2026-11-24T14:00:00Z", "timeline": "Next month"}',NULL,'2026-11-24T14:00:00Z','2026-11-24T14:00:00Z',0,NULL);
INSERT INTO "hubspot_objects" VALUES('emails','9801','{"hs_email_direction": "INCOMING_EMAIL", "hs_email_subject": "Fleet dashboard trial - next steps", "hs_email_text": "Maya asked for a follow-up after the trial ends on 28 Nov.", "hs_timestamp": "2026-11-18T15:00:00Z"}',NULL,'2026-11-18T15:00:00Z','2026-11-18T15:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('emails','9801','contacts','5007',NULL);
INSERT INTO "hubspot_objects" VALUES('emails','9802','{"hs_email_direction": "INCOMING_EMAIL", "hs_email_subject": "Re: Analytics platform renewal", "hs_email_text": "Jordan confirmed renewal talks start in January.", "hs_timestamp": "2026-11-10T12:00:00Z"}',NULL,'2026-11-10T12:00:00Z','2026-11-10T12:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('emails','9802','contacts','5002',NULL);
INSERT INTO "hubspot_objects" VALUES('emails','9803','{"hs_email_direction": "INCOMING_EMAIL", "hs_email_subject": "Demand planning scope", "hs_email_text": "Erin shared the plant list; title on the signature: VP Operations.", "hs_timestamp": "2026-11-05T09:00:00Z"}',NULL,'2026-11-05T09:00:00Z','2026-11-05T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('emails','9803','contacts','5010',NULL);
INSERT INTO "hubspot_objects" VALUES('tasks','9001','{"hs_task_priority": "MEDIUM", "hs_task_status": "NOT_STARTED", "hs_task_subject": "Prep renewal call with Jordan", "hs_task_type": "TODO", "hs_timestamp": "2026-11-28T15:00:00Z"}','302','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('tasks','9001','contacts','5002',NULL);
INSERT INTO "hubspot_objects" VALUES('tasks','9002','{"hs_task_priority": "MEDIUM", "hs_task_status": "COMPLETED", "hs_task_subject": "Send Juniper case study", "hs_task_type": "TODO", "hs_timestamp": "2026-11-28T15:00:00Z"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('tasks','9002','contacts','5006',NULL);
INSERT INTO "hubspot_objects" VALUES('notes','9501','{"hs_note_body": "Erin''s title confirmed by phone as VP Operations; keep it until she confirms a change in writing (Hannah).", "hs_timestamp": "2026-11-12T10:00:00Z"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('notes','9501','contacts','5010',NULL);
INSERT INTO "hubspot_objects" VALUES('notes','9502','{"hs_note_body": "Helix enterprise deal: pricing is confidential to the Enterprise team.", "hs_timestamp": "2026-11-12T10:00:00Z"}','304','2026-10-01T09:00:00Z','2026-10-01T09:00:00Z',0,NULL);
INSERT INTO "hubspot_associations" VALUES('notes','9502','contacts','5004',NULL);
INSERT INTO "hubspot_property_locks" VALUES('contacts','5010','jobtitle','U-704');
INSERT INTO "hubspot_property_locks" VALUES('contacts','5002','hs_lead_status','U-702');
