-- =============================================================================
-- skill_lessons 能力沉淀契约迁移
-- 日期: 2026-12-13
-- 依据: docs/spec-2026-12-13-task-signature-and-gates.md §1.1 / §2.2 / §2.5 / §3 / §4
-- 状态: **仅生成，未执行**。需蒋先生确认后手动执行。
-- 前置: pgvector >= 0.5（本机实测 0.8.6）；kb_chunks.embedding 已用 vector(1024)
-- 影响: 新增 14 列 + 3 约束 + 5 索引。全部新列可空或带默认值，
--       存量 295 行不受影响（不重写、不校验存量）。
-- 执行: set PGCLIENTENCODING=UTF8
--       psql -h 127.0.0.1 -U postgres -d private_agent -f migrate_2026-12-13_skill_lessons_capability.sql
-- 回滚: 见文件末尾（人工执行）
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 0. 前置校验
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'skill_lessons'
    ) THEN
        RAISE EXCEPTION 'skill_lessons 表不存在，迁移中止';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        RAISE EXCEPTION 'pgvector 未安装，迁移中止';
    END IF;
END $$;

-- -----------------------------------------------------------------------------
-- 1. 任务签名（§1.1）
--    注意: 签名中的 scene 与现有列 scope 同义（config 侧叫 scene，DB 侧叫 scope），
--          不新增 scene 列，避免双名。
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS family           VARCHAR(32),
    ADD COLUMN IF NOT EXISTS input_kind       VARCHAR(16),
    ADD COLUMN IF NOT EXISTS output_kind      VARCHAR(16),
    ADD COLUMN IF NOT EXISTS tool_fingerprint CHAR(8);

-- -----------------------------------------------------------------------------
-- 2. 可执行载体（§2.2）
--    procedure 内 tool 为 capability-ref 字符串（§1.6.2）
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS procedure JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS artifacts JSONB NOT NULL DEFAULT '[]'::jsonb;

-- -----------------------------------------------------------------------------
-- 2b. 门一产物（§2.1）
--     counterfactual = {"without": "...", "correct": "..."}
--     即"若无此经验下次做法会不同"，模型据此判断该经验的采纳价值。
--     2026-12-13 补入：初版 DDL 遗漏，导致回填时该字段只留在日志里。
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS counterfactual JSONB;

-- -----------------------------------------------------------------------------
-- 3. 语义索引（§1.1）
--    维度必须 1024: EmbeddingService.embed_single 输出 bge-small-zh 的 512 维
--    padding 至 STORAGE_DIM=1024，与 kb_chunks.embedding 同空间，可直接复用检索逻辑。
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS vec       vector(1024),
    ADD COLUMN IF NOT EXISTS vec_model VARCHAR(64);

-- -----------------------------------------------------------------------------
-- 4. 存留治理（§3 派生 importance / §4 存量处置）
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS sample_count    INT     NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS use_count       INT     NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS last_used_at    TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS legacy          BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS archived_reason VARCHAR(32);

-- -----------------------------------------------------------------------------
-- 5. 偏差检测（§2.4）
--    自引用外键: 分歧方指向被分歧的基准方。基准删除时置空，不级联删经验。
-- -----------------------------------------------------------------------------
ALTER TABLE skill_lessons
    ADD COLUMN IF NOT EXISTS divergence_of BIGINT
        REFERENCES skill_lessons(id) ON DELETE SET NULL;

-- -----------------------------------------------------------------------------
-- 6. 约束（受控枚举 = 硬边界）
--    NOT VALID: 只约束新写入，不扫描存量（存量 family 为 NULL，本就可通过）
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_lessons_family') THEN
        ALTER TABLE skill_lessons ADD CONSTRAINT chk_lessons_family CHECK (
            family IS NULL OR family IN (
                'doc_edit', 'data_derive', 'info_collect', 'visual_output',
                'code_debug', 'env_ops', 'orchestrate', 'doc_translate',
                'code_modify', 'memory_ops', 'academic_coach', 'other'
            )
        ) NOT VALID;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_lessons_archived_reason') THEN
        ALTER TABLE skill_lessons ADD CONSTRAINT chk_lessons_archived_reason CHECK (
            archived_reason IS NULL OR archived_reason IN (
                'boundary_consult', 'to_system_prompt', 'absorbed',
                'pre_gate', 'superseded'
            )
        ) NOT VALID;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_lessons_json_arrays') THEN
        ALTER TABLE skill_lessons ADD CONSTRAINT chk_lessons_json_arrays CHECK (
            jsonb_typeof(procedure) = 'array' AND jsonb_typeof(artifacts) = 'array'
        ) NOT VALID;
    END IF;
END $$;

-- -----------------------------------------------------------------------------
-- 7. 索引
-- -----------------------------------------------------------------------------
-- 合并/偏差判定主路径: 同 family + 同 scope 内比对
CREATE INDEX IF NOT EXISTS idx_lessons_sig
    ON skill_lessons(family, scope) WHERE is_active;

-- 指纹判重（§2.4 merge 前置条件）
CREATE INDEX IF NOT EXISTS idx_lessons_fp
    ON skill_lessons(family, tool_fingerprint) WHERE is_active;

-- 分歧待决队列（§2.5）
CREATE INDEX IF NOT EXISTS idx_lessons_div
    ON skill_lessons(divergence_of) WHERE divergence_of IS NOT NULL;

-- 存量 legacy 统计（A1 断言口径）
CREATE INDEX IF NOT EXISTS idx_lessons_legacy
    ON skill_lessons(legacy) WHERE legacy;

-- 语义召回: 参数与 kb_chunks 的 HNSW 保持一致
CREATE INDEX IF NOT EXISTS idx_lessons_vec
    ON skill_lessons USING hnsw (vec vector_cosine_ops)
    WITH (m = '16', ef_construction = '128');

-- -----------------------------------------------------------------------------
-- 8. 注释（供后续维护者理解字段语义）
-- -----------------------------------------------------------------------------
COMMENT ON COLUMN skill_lessons.family IS
    '任务族，受控枚举 11+other（spec §1.2）。切分判据=procedure 骨架，非主题。';
COMMENT ON COLUMN skill_lessons.input_kind IS
    '输入模态 text/docx/xlsx/pdf/image/url/code/data/mixed，由工具参数路径推导（spec §1.3）。';
COMMENT ON COLUMN skill_lessons.output_kind IS
    '产物类型 docx/xlsx/pptx/code/report_text/answer/none，由工具参数推导。';
COMMENT ON COLUMN skill_lessons.tool_fingerprint IS
    '核心工具集指纹 sha1[:8]，MCP 工具归一为 tool:mcp:*（spec §1.4）。';
COMMENT ON COLUMN skill_lessons.procedure IS
    '结构化步骤数组 [{order,action,tool,args_hint,check}]，tool 为 capability-ref（spec §2.2/§1.6）。';
COMMENT ON COLUMN skill_lessons.artifacts IS
    '依赖清单/脚本路径等可执行产物（P3 预留，本阶段只存不消费）。';
COMMENT ON COLUMN skill_lessons.vec IS
    '经验向量 1024 维（bge-small-zh 512 padding 至 1024，与 kb_chunks 同空间）。';
COMMENT ON COLUMN skill_lessons.vec_model IS
    '向量模型标识，如 BAAI/bge-small-zh-v1.5。跨模型向量不可比较，不一致时降级为结构化匹配。';
COMMENT ON COLUMN skill_lessons.sample_count IS
    '同签名经验被合并的次数（§2.4 merge 时 +1），用于 corroboration 派生 importance。';
COMMENT ON COLUMN skill_lessons.use_count IS
    '被召回且真被用上的次数（§3），P2 才产生非零值。';
COMMENT ON COLUMN skill_lessons.legacy IS
    '存量豁免标记：写入时未要求 procedure，可检索但不可作 canonical（spec §4.5）。';
COMMENT ON COLUMN skill_lessons.archived_reason IS
    '归档原因：boundary_consult / to_system_prompt / absorbed / pre_gate / superseded。';
COMMENT ON COLUMN skill_lessons.divergence_of IS
    '同族同相似度但不同方法时，指向被分歧的经验 id（spec §2.4），构成偏差待决队列。';

-- -----------------------------------------------------------------------------
-- 9. 自检（迁移后立即验证，失败即整体回滚）
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    n_col   INT;
    n_idx   INT;
    n_con   INT;
    n_rows  BIGINT;
BEGIN
    SELECT count(*) INTO n_col
    FROM information_schema.columns
    WHERE table_name = 'skill_lessons'
      AND column_name IN ('family','input_kind','output_kind','tool_fingerprint',
                          'procedure','artifacts','vec','vec_model','sample_count',
                          'use_count','last_used_at','legacy','archived_reason',
                          'divergence_of','counterfactual');
    IF n_col <> 15 THEN
        RAISE EXCEPTION '列数自检失败: 期望 15, 实际 %', n_col;
    END IF;

    SELECT count(*) INTO n_idx
    FROM pg_indexes
    WHERE tablename = 'skill_lessons'
      AND indexname IN ('idx_lessons_sig','idx_lessons_fp','idx_lessons_div',
                        'idx_lessons_legacy','idx_lessons_vec');
    IF n_idx <> 5 THEN
        RAISE EXCEPTION '索引自检失败: 期望 5, 实际 %', n_idx;
    END IF;

    SELECT count(*) INTO n_con
    FROM pg_constraint
    WHERE conrelid = 'skill_lessons'::regclass
      AND conname IN ('chk_lessons_family','chk_lessons_archived_reason','chk_lessons_json_arrays');
    IF n_con <> 3 THEN
        RAISE EXCEPTION '约束自检失败: 期望 3, 实际 %', n_con;
    END IF;

    SELECT count(*) INTO n_rows FROM skill_lessons WHERE is_active;
    RAISE NOTICE '迁移完成。活跃经验 % 条，15 列 / 3 约束 / 5 索引均已就绪。', n_rows;
END $$;

COMMIT;

-- =============================================================================
-- 回滚（默认注释，需人工逐条确认后执行）
-- 注意: DROP COLUMN 会永久丢弃已回填的 procedure / vec 数据，务必先备份。
-- =============================================================================
-- BEGIN;
-- DROP INDEX IF EXISTS idx_lessons_vec;
-- DROP INDEX IF EXISTS idx_lessons_legacy;
-- DROP INDEX IF EXISTS idx_lessons_div;
-- DROP INDEX IF EXISTS idx_lessons_fp;
-- DROP INDEX IF EXISTS idx_lessons_sig;
-- ALTER TABLE skill_lessons DROP CONSTRAINT IF EXISTS chk_lessons_json_arrays;
-- ALTER TABLE skill_lessons DROP CONSTRAINT IF EXISTS chk_lessons_archived_reason;
-- ALTER TABLE skill_lessons DROP CONSTRAINT IF EXISTS chk_lessons_family;
-- ALTER TABLE skill_lessons
--     DROP COLUMN IF EXISTS divergence_of,
--     DROP COLUMN IF EXISTS archived_reason,
--     DROP COLUMN IF EXISTS legacy,
--     DROP COLUMN IF EXISTS last_used_at,
--     DROP COLUMN IF EXISTS use_count,
--     DROP COLUMN IF EXISTS sample_count,
--     DROP COLUMN IF EXISTS vec_model,
--     DROP COLUMN IF EXISTS vec,
--     DROP COLUMN IF EXISTS artifacts,
--     DROP COLUMN IF EXISTS counterfactual,
--     DROP COLUMN IF EXISTS procedure,
--     DROP COLUMN IF EXISTS tool_fingerprint,
--     DROP COLUMN IF EXISTS output_kind,
--     DROP COLUMN IF EXISTS input_kind,
--     DROP COLUMN IF EXISTS family;
-- COMMIT;
