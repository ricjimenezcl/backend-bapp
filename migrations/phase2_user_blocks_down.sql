-- Manual rollback only. Deletes all stored personal blocks.
BEGIN;
DROP TABLE user_blocks;
COMMIT;