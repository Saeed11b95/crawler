-- ============================================================
-- Navistar Parts Data Warehouse — BigQuery Schema
-- OEM-agnostic design: oem_source field on every table
-- ============================================================

-- ============================================================
-- REFERENCE TABLES
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.oem_sources` (
  oem_id        STRING NOT NULL,   -- 'navistar', 'cummins', 'meritor', etc.
  oem_name      STRING NOT NULL,
  portal_base_url STRING,
  created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP()
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.pdc_locations` (
  pdc_code      STRING NOT NULL,   -- '781', '777', '775', etc.
  pdc_name      STRING NOT NULL,   -- 'NAV Midwest PDC'
  region        STRING,            -- 'US', 'CAN', 'MX'
  oem_source    STRING NOT NULL,
  PRIMARY KEY (pdc_code, oem_source) NOT ENFORCED
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.engine_families` (
  engine_family_id  STRING NOT NULL,          -- 'maxxforce_13', 'dt466', 'cummins_isx'
  oem_source        STRING NOT NULL,
  engine_name       STRING NOT NULL,          -- 'MaxxForce 13'
  engine_code       STRING,                   -- factory code
  displacement_cc   INT64,
  fuel_type         STRING,                   -- 'diesel', 'gasoline', 'natural_gas'
  hp_range_min      INT64,
  hp_range_max      INT64,
  year_introduced   INT64,
  year_discontinued INT64,
  notes             STRING,
  PRIMARY KEY (engine_family_id) NOT ENFORCED
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.vmrs_codes` (
  vmrs_system_code    STRING NOT NULL,   -- e.g. '013' = Engine
  vmrs_assembly_code  STRING,            -- e.g. '013001' = Engine Block
  vmrs_component_code STRING,            -- e.g. '013001001' = Cylinder Liner
  system_name         STRING NOT NULL,
  assembly_name       STRING,
  component_name      STRING,
  ata_category        STRING,            -- ATA chapter reference
  PRIMARY KEY (vmrs_system_code, vmrs_assembly_code, vmrs_component_code) NOT ENFORCED
);

-- ============================================================
-- ASSEMBLY HIERARCHY
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.assembly_nodes` (
  node_id         STRING NOT NULL,    -- e.g. 'navistar_prostar_engine_system'
  oem_source      STRING NOT NULL,
  name            STRING NOT NULL,    -- 'Engine Assembly', 'Fuel System'
  level           INT64 NOT NULL,     -- 0=system, 1=assembly, 2=subassembly, 3=component
  parent_id       STRING,             -- FK → assembly_nodes.node_id (NULL for top-level)
  oem_category_code STRING,           -- Navistar structure code or noun code
  vmrs_code       STRING,             -- FK → vmrs_codes for cross-OEM standardization
  description     STRING,
  created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),
  PRIMARY KEY (node_id) NOT ENFORCED
);

-- ============================================================
-- CORE: PARTS MASTER
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.parts_master` (
  -- Identity
  part_id             STRING NOT NULL,    -- Normalized part number (UPPERCASE, trimmed)
  oem_source          STRING NOT NULL,    -- 'navistar'

  -- Descriptions
  description         STRING,             -- Full description from PartDetail
  short_description   STRING,             -- Truncated 30-char from POL header
  uom                 STRING,             -- Unit of measure (EA, KT, etc.)

  -- Physical
  weight_grams        FLOAT64,
  hazardous           BOOL,

  -- Status & lifecycle
  product_status      STRING,             -- A=Active, H=Historical, I=Inactive, R=Replaced, S=Suspense
  service_date        DATE,               -- Date part entered service
  scrap_indicator     BOOL,
  core_indicator      BOOL,
  return_eligible     BOOL,

  -- Portal classification codes (Navistar-specific)
  structure_code      STRING,             -- '01', etc.
  part_type_group_code STRING,            -- '125', etc.
  noun_code           STRING,             -- '4740' — primary part category
  adjective_code      STRING,             -- '017' — subcategory
  sos_code            STRING,             -- Speed of Supply '326'
  release_number      STRING,             -- 'DCN122'
  release_type        STRING,             -- 'CAN'

  -- Supplier / cross-reference starting point
  supplier_part_number  STRING,
  supplier_body_code    STRING,

  -- Market flags
  mkt_method          STRING,             -- DP=Direct+PDC, DS=Direct only, PDC=PDC only, NM=Not marketed
  cbs_can             BOOL,               -- Marketed in Canada
  cbs_mx              BOOL,               -- Marketed in Mexico
  cbs_us              BOOL,               -- Marketed in USA
  order_on_demand     BOOL,
  oversize            BOOL,

  -- Shopify sync (from FULL.xlsx)
  shopify_handle      STRING,
  shopify_title       STRING,
  shopify_price       FLOAT64,            -- Variant Price from Shopify
  shopify_cost        FLOAT64,            -- Cost per item from Shopify
  shopify_category    STRING,
  shopify_tags        STRING,             -- Raw tags string
  shopify_status      STRING,             -- active | draft | archived
  shopify_published   BOOL,

  -- VMRS classification (populated by Standards Agent)
  vmrs_system_code    STRING,
  vmrs_assembly_code  STRING,

  -- Data provenance
  raw_html_path       STRING,             -- Relative path to archived HTML directory
  scraped_at          TIMESTAMP,
  parse_version       STRING,             -- Parser version string (for re-parse tracking)
  data_completeness   FLOAT64,           -- 0-1 score: fraction of expected fields populated

  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),
  updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (part_id, oem_source) NOT ENFORCED
);

-- ============================================================
-- CROSS REFERENCES
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.cross_references` (
  id                  STRING NOT NULL,    -- UUID
  part_id             STRING NOT NULL,    -- FK → parts_master.part_id
  oem_source          STRING NOT NULL,

  xref_part_number    STRING NOT NULL,    -- The cross-reference part number
  xref_brand          STRING,             -- 'Fleetrite', 'Dorman', 'Navistar', etc.
  xref_oem            STRING,             -- OEM of the xref part if known

  relationship_type   STRING NOT NULL,    -- exact | supersede | interchange | oem_to_am | am_to_oem
  bidirectional       BOOL DEFAULT FALSE,

  source              STRING NOT NULL,    -- navistar_portal | fleetpride | research | manual
  confidence          FLOAT64 DEFAULT 1.0, -- 1.0 = from portal (authoritative), <1.0 = inferred

  notes               STRING,
  scraped_at          TIMESTAMP,
  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- FITMENT
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.fitment` (
  id                  STRING NOT NULL,    -- UUID
  part_id             STRING NOT NULL,    -- FK → parts_master.part_id
  oem_source          STRING NOT NULL,

  -- Vehicle identification
  truck_make          STRING,             -- 'International', 'IC Bus', etc.
  truck_model         STRING,             -- 'ProStar', 'LoneStar', '4300', 'LT625', etc.
  truck_series        STRING,             -- 'H', 'HX', 'MV', etc.
  year_start          INT64,
  year_end            INT64,

  -- Engine constraint (critical: same truck, different engine = different part)
  engine_family_id    STRING,             -- FK → engine_families.engine_family_id
  engine_serial_range_start STRING,       -- If fitment is serial-number-specific
  engine_serial_range_end   STRING,

  -- Transmission / other constraints
  transmission_type   STRING,
  axle_config         STRING,             -- '6x4', '4x2', etc.
  gvwr_lbs_min        INT64,
  gvwr_lbs_max        INT64,

  source              STRING NOT NULL,    -- portal_ipc | shopify_tags | research | manual
  confidence          FLOAT64 DEFAULT 1.0,
  notes               STRING,
  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- ASSEMBLY MEMBERSHIP
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.assembly_hierarchy` (
  id                      STRING NOT NULL,   -- UUID
  part_id                 STRING NOT NULL,   -- FK → parts_master.part_id
  oem_source              STRING NOT NULL,
  assembly_node_id        STRING NOT NULL,   -- FK → assembly_nodes.node_id
  quantity_per_assembly   INT64 DEFAULT 1,
  position_notes          STRING,            -- 'Left bank', 'Cylinder 3', etc.
  ipc_figure_reference    STRING,            -- IPC figure number from PartSearchFigures
  created_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- PRICING & AVAILABILITY
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.pricing_availability` (
  id                  STRING NOT NULL,   -- UUID
  part_id             STRING NOT NULL,   -- FK → parts_master.part_id
  oem_source          STRING NOT NULL,

  pdc_code            STRING,            -- FK → pdc_locations.pdc_code
  pdc_name            STRING,            -- Denormalized for query convenience
  quantity_on_hand    INT64,

  dealer_net_price    FLOAT64,           -- USD
  special_price       FLOAT64,
  core_charge         FLOAT64,
  blanket_po          STRING,
  level_discount_pct  FLOAT64,

  currency_code       STRING DEFAULT 'USD',
  scraped_at          TIMESTAMP NOT NULL,
  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- CRAWL LOG (job tracking)
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.raw_crawl_log` (
  id                  STRING NOT NULL,   -- UUID
  part_id             STRING NOT NULL,
  oem_source          STRING NOT NULL DEFAULT 'navistar',

  page_type           STRING NOT NULL,   -- PartDetail | POL | CrossRef | Figures | IPC
  url                 STRING,
  http_status         INT64,
  response_size_bytes INT64,

  crawled_at          TIMESTAMP,
  local_path          STRING,            -- Relative path to archived HTML

  parse_status        STRING DEFAULT 'pending',  -- pending | done | failed | skipped
  parse_version       STRING,
  error_message       STRING,

  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- SERVICE / MAINTENANCE (Phase 3 — DIY Assistant)
-- ============================================================

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.service_procedures` (
  id                  STRING NOT NULL,
  part_id             STRING NOT NULL,   -- FK → parts_master.part_id
  oem_source          STRING NOT NULL,

  procedure_type      STRING,            -- 'removal', 'installation', 'diagnosis', 'torque_spec'
  title               STRING,
  content_markdown    STRING,            -- Parsed procedure text
  torque_specs_json   JSON,              -- {fastener: value_nm, ...}
  tools_required      STRING,            -- comma-separated

  source_url          STRING,
  source_document     STRING,            -- Service manual reference
  source_page         INT64,
  scraped_at          TIMESTAMP,
  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- USEFUL VIEWS
-- ============================================================

-- Active parts with cross-ref count
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_active_parts_summary` AS
SELECT
  pm.part_id,
  pm.oem_source,
  pm.description,
  pm.product_status,
  pm.noun_code,
  pm.shopify_price,
  pm.data_completeness,
  COUNT(DISTINCT cr.id) AS xref_count,
  COUNT(DISTINCT f.id)  AS fitment_count
FROM `{project}.{dataset}.parts_master` pm
LEFT JOIN `{project}.{dataset}.cross_references` cr
  ON cr.part_id = pm.part_id AND cr.oem_source = pm.oem_source
LEFT JOIN `{project}.{dataset}.fitment` f
  ON f.part_id = pm.part_id AND f.oem_source = pm.oem_source
WHERE pm.product_status IN ('A', 'H')
GROUP BY 1, 2, 3, 4, 5, 6, 7;

-- Parts missing fitment data (priority for research agent)
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_parts_missing_fitment` AS
SELECT pm.part_id, pm.oem_source, pm.description, pm.noun_code, pm.data_completeness
FROM `{project}.{dataset}.parts_master` pm
LEFT JOIN `{project}.{dataset}.fitment` f
  ON f.part_id = pm.part_id AND f.oem_source = pm.oem_source
WHERE f.id IS NULL
  AND pm.product_status = 'A';

-- Assembly tree flattened (for BOM traversal)
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_assembly_tree` AS
WITH RECURSIVE tree AS (
  SELECT node_id, name, level, parent_id, oem_source,
         CAST(name AS STRING) AS path
  FROM `{project}.{dataset}.assembly_nodes`
  WHERE parent_id IS NULL
  UNION ALL
  SELECT n.node_id, n.name, n.level, n.parent_id, n.oem_source,
         CONCAT(t.path, ' > ', n.name) AS path
  FROM `{project}.{dataset}.assembly_nodes` n
  JOIN tree t ON n.parent_id = t.node_id
)
SELECT * FROM tree;

-- ============================================================
-- CHASSIS / VIN FITMENT LAYER  (Phase 1.5)
-- ============================================================

-- One row per physical truck (VIN).
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.chassis` (
  chassis_id            STRING NOT NULL,   -- Navistar internal chass_id (e.g. '91018')
  chassis_number        STRING NOT NULL,   -- Last 8 chars of VIN (e.g. '1J010087')
  full_vin              STRING,            -- Full 17-char VIN
  oem_source            STRING NOT NULL DEFAULT 'navistar',

  model                 STRING,            -- '5600I 6X4'
  model_family_code     STRING,            -- '5600'
  model_code            STRING,            -- 'DF56700'
  build_date            DATE,

  engine_serial_number  STRING,            -- '035014123'
  engine_oem            STRING,            -- 'cummins' | 'navistar'

  gvwr_lbs              INT64,
  wheel_base_in         FLOAT64,
  gear_ratio            FLOAT64,

  sold_to               STRING,
  dealer_number         STRING,
  recall_pending        BOOL,

  raw_html_path         STRING,
  raw_excel_path        STRING,
  scraped_at            TIMESTAMP,
  parse_version         STRING,
  created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (chassis_id) NOT ENFORCED
);

-- Build option codes (Line Set Ticket entries) per chassis.
-- Each unit code represents one factory-installed system option.
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.unit_codes` (
  id                STRING NOT NULL,   -- UUID
  chassis_id        STRING NOT NULL,   -- FK → chassis.chassis_id
  chassis_number    STRING NOT NULL,   -- Denormalized for convenience

  unit_grp_code     STRING NOT NULL,   -- '01', '02', ... (system group)
  unit_code         STRING NOT NULL,   -- '0001104'
  description       STRING,            -- 'FRAME RAILS 110,000 PSI YIELD 377.4"'
  fetr_id           STRING,            -- Navistar feature ID (for ChassisParts URL)

  created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- All parts fitted to a specific chassis, sourced from chassisPartsExcel.
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.chassis_parts` (
  id                STRING NOT NULL,   -- UUID
  chassis_id        STRING NOT NULL,   -- FK → chassis.chassis_id
  chassis_number    STRING NOT NULL,   -- Denormalized

  unit_code         STRING,            -- FK → unit_codes.unit_code (build option)
  unit_grp_code     STRING,            -- Group within unit_code
  part_id           STRING NOT NULL,   -- FK → parts_master.part_id
  description       STRING,            -- Part description from Excel (may differ from master)
  quantity          INT64  DEFAULT 1,

  source            STRING DEFAULT 'chassis_excel',  -- 'chassis_excel' | 'chassis_parts_page'
  scraped_at        TIMESTAMP,
  created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),

  PRIMARY KEY (id) NOT ENFORCED
);

-- ============================================================
-- CHASSIS VIEWS
-- ============================================================

-- "Which trucks (VINs) use part X?" — primary fitment query
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_part_fitment_by_vin` AS
SELECT
  cp.part_id,
  c.full_vin,
  c.chassis_number,
  c.model,
  c.model_family_code,
  c.build_date,
  c.engine_serial_number,
  c.engine_oem,
  c.gvwr_lbs,
  cp.unit_code,
  cp.quantity
FROM `{project}.{dataset}.chassis_parts` cp
JOIN `{project}.{dataset}.chassis` c
  ON cp.chassis_id = c.chassis_id;

-- "What parts does chassis X have?" — per-VIN BOM
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_chassis_bom` AS
SELECT
  c.chassis_number,
  c.full_vin,
  c.model,
  c.build_date,
  cp.unit_code,
  cp.unit_grp_code,
  cp.part_id,
  pm.description,
  pm.product_status,
  cp.quantity
FROM `{project}.{dataset}.chassis_parts` cp
JOIN `{project}.{dataset}.chassis` c
  ON cp.chassis_id = c.chassis_id
LEFT JOIN `{project}.{dataset}.parts_master` pm
  ON pm.part_id = cp.part_id AND pm.oem_source = c.oem_source;

-- Model-level parts coverage: how many unique VINs use each part per model
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.v_part_model_coverage` AS
SELECT
  cp.part_id,
  c.model_family_code,
  c.model,
  COUNT(DISTINCT c.chassis_id) AS vin_count,
  MIN(c.build_date)            AS earliest_build,
  MAX(c.build_date)            AS latest_build
FROM `{project}.{dataset}.chassis_parts` cp
JOIN `{project}.{dataset}.chassis` c
  ON cp.chassis_id = c.chassis_id
GROUP BY 1, 2, 3;
