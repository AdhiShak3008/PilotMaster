reset_tokens = {}

import secrets

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)

from fastapi.security import (
    OAuth2PasswordRequestForm,
)

from sqlalchemy.orm import Session

from DocPilot.backend.app.db.session import get_db

from DocPilot.backend.app.models.user import User

from DocPilot.backend.app.schemas.auth import (
    UserCreate,
)

from DocPilot.backend.app.schemas.password import (
    ForgotPasswordRequest,
    ResetPasswordRequest,
)

from DocPilot.backend.app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
)

from DocPilot.backend.app.core.dependencies import (
    get_current_user,
)

router = APIRouter()


@router.post("/signup")
def signup(
    user: UserCreate,
    db: Session = Depends(get_db),
):

    existing_user = db.query(User).filter(User.email == user.email).first()

    if existing_user:

        raise HTTPException(
            status_code=400,
            detail="Email already registered",
        )

    new_user = User(
        username=user.username,
        email=user.email,
        hashed_password=hash_password(user.password),
    )

    db.add(new_user)

    db.commit()

    db.refresh(new_user)

    return {"message": "User created successfully"}


@router.post("/login")
def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):

    db_user = db.query(User).filter(User.email == form_data.username).first()

    if not db_user:

        raise HTTPException(
            status_code=401,
            detail="Invalid credentials",
        )

    if not verify_password(
        form_data.password,
        db_user.hashed_password,
    ):

        raise HTTPException(
            status_code=401,
            detail="Invalid credentials",
        )

    access_token = create_access_token(data={"sub": db_user.email})

    return {
        "access_token": access_token,
        "token_type": "bearer",
    }


@router.post("/demo")
def demo_login(
    persona: str = "normal",
    db: Session = Depends(get_db),
):
    """Single-round-trip demo login supporting 3 personas: normal | member | admin."""
    from DocPilot.backend.app.models.workspace import Workspace, WorkspaceMember
    import json as _json

    p = (persona or "normal").strip().lower()
    if p not in ("normal", "member", "admin"):
        p = "normal"

    persona_map = {
        "normal": ("demo@pilotmaster.ai", "demo_pilot", "free"),
        "member": ("corpus_member@pilotmaster.ai", "corpus_member", "pro"),
        "admin": ("corpus_admin@pilotmaster.ai", "corpus_admin", "pro"),
    }
    email, username, plan = persona_map[p]

    db_user = db.query(User).filter(User.email == email).first()
    if not db_user:
        db_user = User(
            username=username,
            email=email,
            hashed_password=hash_password("demo12345"),
            plan=plan,
        )
        db.add(db_user)
        db.commit()
        db.refresh(db_user)

    default_workspace = None
    if p in ("admin", "member"):
        admin_user = db.query(User).filter(User.email == "corpus_admin@pilotmaster.ai").first()
        if not admin_user:
            admin_user = User(
                username="corpus_admin",
                email="corpus_admin@pilotmaster.ai",
                hashed_password=hash_password("demo12345"),
                plan="pro",
            )
            db.add(admin_user)
            db.commit()
            db.refresh(admin_user)

        ws = db.query(Workspace).filter(Workspace.slug == "enterprise-corpus-lab").first()
        if not ws:
            ws = Workspace(
                name="Enterprise Corpus Lab",
                slug="enterprise-corpus-lab",
                owner_id=admin_user.id,
                mode="corpus",
                qdrant_collection="pilotmaster_default",
                doc_limit=None,
            )
            db.add(ws)
            db.commit()
            db.refresh(ws)

        mem = (
            db.query(WorkspaceMember)
            .filter(
                WorkspaceMember.workspace_id == ws.id,
                WorkspaceMember.user_id == db_user.id,
            )
            .first()
        )
        if not mem:
            mem = WorkspaceMember(
                workspace_id=ws.id,
                user_id=db_user.id,
                role="admin" if p == "admin" else "member",
                acl_groups_json=_json.dumps(["all", p]),
            )
            db.add(mem)
            db.commit()

        default_workspace = {
            "id": ws.id,
            "name": ws.name,
            "slug": ws.slug,
            "mode": ws.mode,
            "role": mem.role,
        }

    access_token = create_access_token(data={"sub": db_user.email})
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "persona": p,
        "default_workspace": default_workspace,
        "user": {
            "id": db_user.id,
            "username": db_user.username,
            "email": db_user.email,
            "plan": db_user.plan,
        },
    }


@router.get("/me")
def get_me(current_user=Depends(get_current_user)):

    return {
        "id": current_user.id,
        "username": current_user.username,
        "email": current_user.email,
        "plan": current_user.plan,
    }


@router.post("/forgot-password")
def forgot_password(
    email_data: ForgotPasswordRequest,
    db: Session = Depends(get_db),
):

    user = db.query(User).filter(User.email == email_data.email).first()

    if not user:

        raise HTTPException(
            status_code=404,
            detail="User not found",
        )

    token = secrets.token_hex(16)

    reset_tokens[token] = user.email

    return {"reset_token": token}


@router.post("/reset-password")
def reset_password(
    data: ResetPasswordRequest,
    db: Session = Depends(get_db),
):

    token = data.token

    new_password = data.new_password

    if token not in reset_tokens:

        raise HTTPException(
            status_code=400,
            detail="Invalid token",
        )

    email = reset_tokens[token]

    user = db.query(User).filter(User.email == email).first()

    user.hashed_password = hash_password(new_password)

    db.commit()

    del reset_tokens[token]

    return {"message": "Password reset successful"}
