"""Wire compatibility for delivery manifests saved before per-device evidence."""

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer


class DeliveryManifestWire(BaseModel):
    @model_serializer(mode="wrap")
    def serialize_manifest(self, handler: SerializerFunctionWrapHandler):
        fields = handler(self)
        if fields.get("device_executions") is None:
            fields.pop("device_executions", None)
        return fields
