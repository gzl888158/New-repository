#!/usr/bin/env python3
"""Clear pending AGI actions queue to unblock trading."""
import json
import os
from pathlib import Path

def clear_pending_actions():
    """Clear the pending actions queue."""
    queue_file = Path("data/agi_pending_actions.json")
    
    if not queue_file.exists():
        print("[OK] No pending actions file found")
        return
    
    # Backup before clearing
    backup_file = Path("data/agi_pending_actions.json.backup")
    if queue_file.exists():
        with open(queue_file, 'r', encoding='utf-8') as f:
            content = f.read()
        with open(backup_file, 'w', encoding='utf-8') as f:
            f.write(content)
        print(f"[OK] Backed up to {backup_file}")
    
    # Clear the queue
    with open(queue_file, 'w', encoding='utf-8') as f:
        json.dump([], f, indent=2)
    
    print("[OK] Cleared pending actions queue")
    
    # Count items in backup
    try:
        with open(backup_file, 'r', encoding='utf-8') as f:
            items = json.load(f)
        print(f"[OK] Cleared {len(items)} pending actions")
    except:
        pass

if __name__ == "__main__":
    clear_pending_actions()
