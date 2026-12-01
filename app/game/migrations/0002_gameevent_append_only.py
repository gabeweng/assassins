"""Make game_gameevent append-only at the database level.

UPDATE and DELETE raise, unless the transaction set `assassins.allow_purge = on`
(see game.services.purge_game), which is how a finished game's data is deleted.
"""

from django.db import migrations

FORWARD = """
CREATE FUNCTION game_event_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('assassins.allow_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'game_gameevent is append-only (% blocked)', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER game_event_append_only
BEFORE UPDATE OR DELETE ON game_gameevent
FOR EACH ROW EXECUTE FUNCTION game_event_append_only();
"""

BACKWARD = """
DROP TRIGGER IF EXISTS game_event_append_only ON game_gameevent;
DROP FUNCTION IF EXISTS game_event_append_only();
"""


class Migration(migrations.Migration):
    dependencies = [("game", "0001_initial")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
