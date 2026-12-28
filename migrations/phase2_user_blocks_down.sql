-- Manual rollback only. Deletes all stored personal blocks.
BEGIN;
DROP TABLE IF EXISTS user_blocks;
COMMIT;