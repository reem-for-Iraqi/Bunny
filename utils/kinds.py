"""أسماء الأنواع المشتركة. تيليثون لا يصف أنواعه، فأحداثه وعملاؤه Any باسم يوضح المقصود."""
from typing import Any, TypeAlias

Event: TypeAlias = Any
Client: TypeAlias = Any
# صف الإعدادات كما تعيده القاعدة أو بعد تحويله إلى قاموس.
Settings: TypeAlias = Any
# صف من القاعدة أو None عند غيابه.
Row: TypeAlias = Any
