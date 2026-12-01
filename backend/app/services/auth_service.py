import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime, timedelta, UTC

from app.core.exceptions import InvalidCredentialsError
from app.core.security import (
    DUMMY_HASH,
    create_access_token,
    hash_password,
    verify_password,
    create_refresh_token,
    hash_refresh_token
)

from app.core.enums import RevocationReason
from app.core.config import get_settings
from app.models import User
from app.repositories.user_repository import UserRepository
from app.repositories.refresh_token_repository import RefreshTokenRepository
from app.schemas.user import UserCreate
from app.schemas.auth import TokenPair


class AuthService:
    def __init__(
        self, 
        session: AsyncSession, 
        users: UserRepository, 
        refresh_tokens: RefreshTokenRepository
        ) -> None:
        self._session = session
        self._users = users
        self._refresh_tokens = refresh_tokens

    async def register(self, data: UserCreate) -> User:
        password_hash = await hash_password(data.password)
        user = await self._users.create(
            username=data.username,
            email=data.email,
            password_hash=password_hash,
        )
        await self._session.commit()
        return user

    async def login(self, email: str, password: str) -> TokenPair:
        user = await self._users.get_by_email(email)

        # Always verify against some hash, so an unknown email costs the
        # same time as a wrong password.
        stored_hash = user.password_hash if user else DUMMY_HASH
        is_valid, new_hash = await verify_password(password, stored_hash)

        if user is None or not is_valid:
            raise InvalidCredentialsError
        
        access_token = create_access_token(user.id)
        
        settings = get_settings()    
        now = datetime.now(UTC)
            
        family_id = uuid.uuid4()
        expires_at = now + timedelta(
            days=settings.refresh_token_expire_days
        )
        absolute_expires_at = now + timedelta(
            days=settings.session_expire_days
        )
        refresh_token = create_refresh_token()
        token_hash = hash_refresh_token(refresh_token)
        
        await self._refresh_tokens.create(user_id=user.id, 
                                    family_id=family_id,
                                    token_hash=token_hash,
                                    expires_at=expires_at,
                                    absolute_expires_at=absolute_expires_at,
        )
        
        if new_hash is not None:
            user.password_hash = new_hash
            
        await self._session.commit()

        return TokenPair(access_token=access_token,
                         refresh_token=refresh_token
        )
        
    async def refresh(self, refresh_token: str) -> TokenPair:
        token_hash = hash_refresh_token(refresh_token)
        token = await self._refresh_tokens.get_by_hash(token_hash)
        
        now = datetime.now(UTC)
        
        if not token:
            raise InvalidCredentialsError
        
        if token.revoked_at:
            if token.revocation_reason == RevocationReason.ROTATED:
                await self._refresh_tokens.revoke_family(
                    family_id=token.family_id, 
                    reason=RevocationReason.REUSE_DETECTED
                )
                await self._session.commit()
            raise InvalidCredentialsError
            
        if token.expires_at <= now:
            raise InvalidCredentialsError

        if token.absolute_expires_at <= now:
            raise InvalidCredentialsError
        
        settings = get_settings()

        new_expires_at = min(
            now + timedelta(days=settings.refresh_token_expire_days),
            token.absolute_expires_at
        )
        
        new_refresh_token = create_refresh_token()
        new_hash_token = hash_refresh_token(new_refresh_token)
    
        self._refresh_tokens.revoke(token=token, reason=RevocationReason.ROTATED)
        
        created_refresh_token = await self._refresh_tokens.create(
            user_id=token.user_id,
            family_id=token.family_id,
            token_hash=new_hash_token,
            expires_at=new_expires_at,
            absolute_expires_at=token.absolute_expires_at
        )
        
        self._refresh_tokens.set_replaced_by(token=token, replacement_id=created_refresh_token.id)
        
        new_access_token = create_access_token(user_id=created_refresh_token.user_id)
        
        await self._session.commit()
        
        return TokenPair(access_token=new_access_token,
                         refresh_token=new_refresh_token)