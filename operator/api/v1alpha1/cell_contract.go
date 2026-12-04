package v1alpha1

// Labels and annotations on cell pods. They are the contract between the
// operator and the gateway; both sides must use exactly these keys.
const (
	// LabelName marks every cell pod; its value is CellAppName.
	LabelName = "app.kubernetes.io/name"
	// LabelInstance carries the name of the BrowserPool a cell belongs to.
	LabelInstance = "app.kubernetes.io/instance"
	// LabelManagedBy marks objects this operator owns; its value is ManagedBy.
	LabelManagedBy = "app.kubernetes.io/managed-by"
	// LabelTemplateHash identifies the pod template a cell was created from.
	// It is private to the operator, which uses it to find outdated cells.
	LabelTemplateHash = "chrome-cell.peterrauscher.dev/template-hash"
	// LabelLeased is set to "true" by the gateway in the same patch that
	// writes the lease, so a PodDisruptionBudget can protect leased cells.
	LabelLeased = "chrome-cell.peterrauscher.dev/leased"
	// LabelProfile says whether the cell keeps its profile across sessions:
	// ProfilePersistent or ProfileEphemeral. The operator sets it at
	// creation; the gateway never hands a persistent cell to a request that
	// names neither a pool nor a cell.
	LabelProfile      = "chrome-cell.peterrauscher.dev/profile"
	ProfilePersistent = "persistent"
	ProfileEphemeral  = "ephemeral"

	CellAppName = "chrome-cell"
	ManagedBy   = "chrome-cell-operator"

	// AnnotationLease is present while a session holds the cell. Only the
	// gateway writes it; the operator only checks its presence.
	AnnotationLease = "chrome-cell.peterrauscher.dev/lease"
)

// Condition types and reasons reported in BrowserPool status.
const (
	// ConditionReady is True when at least the desired number of cells are
	// ready. A cell that cannot be created sets it False with one of the
	// problem reasons, whose message names the cell and the cause.
	ConditionReady      = "Ready"
	ReasonCellsReady    = "CellsReady"
	ReasonCellsNotReady = "CellsNotReady"
	// ReasonCreateFailed: the API server rejected a cell or its profile claim
	// (Pod Security, quota, ...).
	ReasonCreateFailed = "CreateFailed"
	// ReasonCellNameTaken: a pod this operator does not manage holds a cell's name.
	ReasonCellNameTaken = "CellNameTaken"
	// ReasonProfileClaimTerminating: a cell waits for its profile claim, which
	// is being deleted, to go away before it can be recreated with a new one.
	ReasonProfileClaimTerminating = "ProfileClaimTerminating"
	// ReasonProfileClaimLost: a cell's profile claim lost its volume. The
	// operator deletes nothing; an administrator decides.
	ReasonProfileClaimLost = "ProfileClaimLost"

	// ConditionUpToDate is True when every cell runs the current pod template.
	ConditionUpToDate         = "UpToDate"
	ReasonAllCellsUpdated     = "AllCellsUpdated"
	ReasonRolloutInProgress   = "RolloutInProgress"
	ReasonOutdatedCellsLeased = "OutdatedCellsLeased"
)
