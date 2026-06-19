from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_device
from app.db.session import get_db
from app.models.comando_irrigacao import ComandoIrrigacao
from app.models.cronograma_cuidado import CronogramaCuidado
from app.models.especie import Especie
from app.models.evento_irrigacao import EventoIrrigacao
from app.models.item_cronograma import ItemCronograma
from app.models.leitura_sensor import LeituraSensor
from app.models.planta import Planta
from app.services.evento_notificacao_service import processar_evento_sensor
from app.services.notificacao_service import gerar_notificacao
from app.schemas.esp32 import (
    ComandoESP32Response,
    ComandoIrrigacaoCreate,
    ComandoIrrigacaoResponse,
    EventoIrrigacaoCreate,
    EventoIrrigacaoResponse,
    IrrigarResponse,
    LeituraSensorCreate,
    LeituraSensorResponse,
    StatusPlantaResponse,
    UltimaIrrigacaoStatus,
    UltimaLeituraStatus,
)

router = APIRouter(tags=["IoT"])


def _get_planta_or_404(planta_id: int, db: Session) -> Planta:
    planta = db.execute(
        select(Planta).where(Planta.id_planta == planta_id)
    ).scalar_one_or_none()
    if not planta:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Planta não encontrada")
    return planta


@router.post("/leituras", response_model=LeituraSensorResponse, status_code=status.HTTP_201_CREATED)
def registrar_leitura(
    data: LeituraSensorCreate,
    db: Session = Depends(get_db),
    _=Depends(get_device),
):
    planta = _get_planta_or_404(data.planta_id, db)
    leitura = LeituraSensor(
        id_planta=data.planta_id,
        umidade_percentual=data.umidade_percentual,
        adc_bruto=data.adc_bruto,
    )
    db.add(leitura)
    db.commit()
    db.refresh(leitura)

    especie = db.get(Especie, planta.id_especie)
    umidade_min, umidade_max = _resolver_thresholds(planta, especie)
    processar_evento_sensor(
        db=db,
        user_id=planta.id_usuario,
        planta_id=data.planta_id,
        umidade=data.umidade_percentual,
        sensor_ok=True,
        umidade_min=umidade_min,
        umidade_max=umidade_max,
    )

    return leitura


@router.get("/leituras/{planta_id}", response_model=list[LeituraSensorResponse])
def listar_leituras(
    planta_id: int,
    limit: int = Query(default=100, le=500),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    _get_planta_or_404(planta_id, db)
    rows = db.execute(
        select(LeituraSensor)
        .where(LeituraSensor.id_planta == planta_id)
        .order_by(LeituraSensor.timestamp.desc())
        .limit(limit)
        .offset(offset)
    ).scalars().all()
    return rows


@router.post("/irrigacao", response_model=EventoIrrigacaoResponse, status_code=status.HTTP_201_CREATED)
def registrar_evento_irrigacao(
    data: EventoIrrigacaoCreate,
    db: Session = Depends(get_db),
    _=Depends(get_device),
):
    planta = _get_planta_or_404(data.planta_id, db)
    evento = EventoIrrigacao(
        id_planta=data.planta_id,
        duracao_segundos=data.duracao_segundos,
    )
    db.add(evento)
    db.commit()
    db.refresh(evento)

    item_em_execucao = db.execute(
        select(ItemCronograma)
        .join(CronogramaCuidado, ItemCronograma.id_cronograma == CronogramaCuidado.id_cronograma)
        .where(
            CronogramaCuidado.id_planta == data.planta_id,
            ItemCronograma.status_execucao == "em_execucao",
        )
        .order_by(ItemCronograma.data_prevista.asc())
        .limit(1)
    ).scalar_one_or_none()

    if item_em_execucao:
        item_em_execucao.status_execucao = "executado"
        item_em_execucao.data_execucao = datetime.now(timezone.utc)
        db.commit()
        gerar_notificacao(
            db=db,
            user_id=planta.id_usuario,
            tipo="irrigacao_cronograma",
            titulo="Irrigação conforme recomendação da IA",
            mensagem=f"Sua planta foi regada conforme o cronograma por {data.duracao_segundos}s",
            planta_id=data.planta_id,
        )
    else:
        gerar_notificacao(
            db=db,
            user_id=planta.id_usuario,
            tipo="irrigacao_automatica",
            titulo="Irrigação automática realizada",
            mensagem=f"Sua planta foi regada automaticamente por {data.duracao_segundos}s",
            planta_id=data.planta_id,
        )

    return evento


@router.get("/irrigacao/{planta_id}", response_model=list[EventoIrrigacaoResponse])
def listar_eventos_irrigacao(
    planta_id: int,
    limit: int = Query(default=100, le=500),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    _get_planta_or_404(planta_id, db)

    umidade_subq = (
        select(LeituraSensor.umidade_percentual)
        .where(
            LeituraSensor.id_planta == EventoIrrigacao.id_planta,
            LeituraSensor.timestamp <= EventoIrrigacao.timestamp,
        )
        .order_by(LeituraSensor.timestamp.desc())
        .limit(1)
        .correlate(EventoIrrigacao)
        .scalar_subquery()
    )

    rows = db.execute(
        select(
            EventoIrrigacao.id_evento,
            EventoIrrigacao.id_planta,
            EventoIrrigacao.duracao_segundos,
            EventoIrrigacao.timestamp,
            umidade_subq.label("umidade_antes"),
        )
        .where(EventoIrrigacao.id_planta == planta_id)
        .order_by(EventoIrrigacao.timestamp.desc())
        .limit(limit)
        .offset(offset)
    ).mappings().all()

    return [dict(row) for row in rows]


@router.post("/irrigar", response_model=IrrigarResponse)
def solicitar_irrigacao(
    data: ComandoIrrigacaoCreate,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    _get_planta_or_404(data.planta_id, db)

    existente = db.execute(
        select(ComandoIrrigacao).where(
            ComandoIrrigacao.id_planta == data.planta_id,
            ComandoIrrigacao.pendente.is_(True),
        )
    ).scalar_one_or_none()

    if existente:
        return IrrigarResponse(
            mensagem="Já existe um comando pendente para esta planta",
            comando=ComandoIrrigacaoResponse.model_validate(existente),
        )

    comando = ComandoIrrigacao(id_planta=data.planta_id, pendente=True)
    db.add(comando)
    db.commit()
    db.refresh(comando)
    return IrrigarResponse(
        mensagem="Comando de irrigação criado com sucesso",
        comando=ComandoIrrigacaoResponse.model_validate(comando),
    )


_UMIDADE_MINIMA_DEFAULT = 30.0
_UMIDADE_MAXIMA_DEFAULT = 80.0


def _resolver_thresholds(planta: Planta, especie: Especie | None) -> tuple[float, float]:
    umidade_min = (
        float(planta.faixa_umidade_min) if planta.faixa_umidade_min is not None
        else (float(especie.faixa_umidade_min) if especie and especie.faixa_umidade_min is not None
              else _UMIDADE_MINIMA_DEFAULT)
    )
    umidade_max = (
        float(planta.faixa_umidade_max) if planta.faixa_umidade_max is not None
        else (float(especie.faixa_umidade_max) if especie and especie.faixa_umidade_max is not None
              else _UMIDADE_MAXIMA_DEFAULT)
    )
    return umidade_min, umidade_max


@router.get("/comando/{planta_id}", response_model=ComandoESP32Response)
def consultar_comando(
    planta_id: int,
    db: Session = Depends(get_db),
    _=Depends(get_device),
):
    planta = _get_planta_or_404(planta_id, db)
    especie = db.get(Especie, planta.id_especie)
    umidade_minima, umidade_maxima = _resolver_thresholds(planta, especie)

    comando = db.execute(
        select(ComandoIrrigacao)
        .where(
            ComandoIrrigacao.id_planta == planta_id,
            ComandoIrrigacao.pendente.is_(True),
        )
        .order_by(ComandoIrrigacao.criado_em.desc())
        .limit(1)
    ).scalar_one_or_none()

    if not comando:
        item_cronograma = db.execute(
            select(ItemCronograma)
            .join(CronogramaCuidado, ItemCronograma.id_cronograma == CronogramaCuidado.id_cronograma)
            .where(
                CronogramaCuidado.id_planta == planta_id,
                CronogramaCuidado.ativo.is_(True),
                ItemCronograma.tipo_cuidado == "irrigacao",
                ItemCronograma.status_execucao == "pendente",
                ItemCronograma.data_prevista <= datetime.now(timezone.utc),
            )
            .order_by(ItemCronograma.data_prevista.asc())
            .limit(1)
        ).scalar_one_or_none()

        if not item_cronograma:
            return ComandoESP32Response(irrigar=False, umidade_minima=umidade_minima, umidade_maxima=umidade_maxima)

        item_cronograma.status_execucao = "em_execucao"
        db.commit()
        return ComandoESP32Response(irrigar=True, umidade_minima=umidade_minima, umidade_maxima=umidade_maxima)

    comando.pendente = False
    db.commit()
    return ComandoESP32Response(irrigar=True, umidade_minima=umidade_minima, umidade_maxima=umidade_maxima)


@router.get("/status/{planta_id}", response_model=StatusPlantaResponse)
def status_planta(
    planta_id: int,
    db: Session = Depends(get_db),
    _=Depends(get_current_user),
):
    _get_planta_or_404(planta_id, db)

    ultima_leitura = db.execute(
        select(LeituraSensor)
        .where(LeituraSensor.id_planta == planta_id)
        .order_by(LeituraSensor.timestamp.desc())
        .limit(1)
    ).scalar_one_or_none()

    ultimo_evento = db.execute(
        select(EventoIrrigacao)
        .where(EventoIrrigacao.id_planta == planta_id)
        .order_by(EventoIrrigacao.timestamp.desc())
        .limit(1)
    ).scalar_one_or_none()

    tem_pendente = db.execute(
        select(ComandoIrrigacao)
        .where(
            ComandoIrrigacao.id_planta == planta_id,
            ComandoIrrigacao.pendente.is_(True),
        )
        .limit(1)
    ).scalar_one_or_none()

    # Firmware envia leitura a cada 30s; 90s = 3 ciclos sem resposta → offline
    _OFFLINE_THRESHOLD_SECONDS = 90
    dispositivo_online = False
    if ultima_leitura is not None:
        agora = datetime.now(timezone.utc)
        ultima_ts = ultima_leitura.timestamp
        if ultima_ts.tzinfo is None:
            ultima_ts = ultima_ts.replace(tzinfo=timezone.utc)
        dispositivo_online = (agora - ultima_ts).total_seconds() <= _OFFLINE_THRESHOLD_SECONDS

    return StatusPlantaResponse(
        ultima_leitura=UltimaLeituraStatus.model_validate(ultima_leitura) if ultima_leitura else None,
        ultimo_evento_irrigacao=UltimaIrrigacaoStatus.model_validate(ultimo_evento) if ultimo_evento else None,
        tem_comando_pendente=tem_pendente is not None,
        dispositivo_online=dispositivo_online,
    )
