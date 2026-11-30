"""Small resource reservation adapter for bot, Studio and resumable workers."""
from dataclasses import dataclass
from azella.platform_access import AccessEngine, enabled


@dataclass
class Reservation:
    engine: object
    event_key: str
    replayed: bool = False

    def complete(self,*,success=True,imports=None,media=None):
        if self.engine is not None:
            return self.engine.finish_resources(self.event_key,success=success,imports=imports,media=media)
        return 'committed' if success else 'released'


def reserve(root_path,user_id,action,event_key,*,group_id=None,imports=0,media=0,storage_bytes=0,object_key=None,module=None):
    # The legacy rollout still applies physical storage and decoded-image caps.
    if not enabled():return Reservation(None,event_key)
    engine=AccessEngine(root_path)
    engine.initialize()
    result=engine.reserve_resources(user_id,action,event_key,group_id=group_id,imports=imports,media=media,storage_bytes=storage_bytes,object_key=object_key,module=module)
    if not result.allowed:raise PermissionError(result.reason)
    return Reservation(engine,event_key,result.reason=='replayed')


def release_storage(root_path,object_key):
    engine=AccessEngine(root_path)
    if enabled():engine.initialize()
    else:
        from pathlib import Path
        from azella_core.catalog_storage import reading
        if not Path(root_path).is_file():return 0
        with reading(root_path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_storage_objects'").fetchone():return 0
    return engine.release_storage_object(object_key)


def finish(root_path,event_key,*,success=True,imports=None,media=None):
    engine=AccessEngine(root_path)
    if enabled():engine.initialize()
    else:
        from pathlib import Path
        from azella_core.catalog_storage import reading
        if not Path(root_path).is_file():return 'committed' if success else 'released'
        with reading(root_path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_resource_events'").fetchone():return 'committed' if success else 'released'
            if not db.execute('SELECT 1 FROM platform_resource_events WHERE event_key=?',(event_key,)).fetchone():return 'committed' if success else 'released'
    return engine.finish_resources(event_key,success=success,imports=imports,media=media)


def reconcile_storage(root_path,user_id,objects,*,group_id=None):
    """Register trusted existing objects before admission after private rollout.

    Callers derive this inventory from their own authenticated library, never
    from request fields. Existing over-quota data remains intact; new allocations
    are denied until usage falls within the agreed and technical limits.
    """
    if not enabled():return 0
    engine=AccessEngine(root_path);engine.initialize()
    from azella.resource_quotas import reconcile_storage as reconcile
    return reconcile(engine,user_id,objects,group_id=group_id)
